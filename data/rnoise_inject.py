#!/usr/bin/env python3
"""Standalone R-noise CSV injector inspired by mshubhankar/DPMeasures.

Python 3.7+; standard-library only.

The default model follows the repository's R-noise mechanics:
  * floor(noise_fraction * TOTAL table cells) random injection attempts;
  * target cells are sampled with replacement from nonmissing cells in
    eligible columns (by default, all columns);
  * typo with probability 0.5 (append ASCII letter to strings, perturb a
    single digit of numbers), otherwise sample from the ORIGINAL column domain;
  * replacement may sample the original value, and cells may be hit repeatedly.

Differences from the upstream code:
  * reproducible local RNG per (seed, noise level) combination;
  * all columns are eligible unless --columns or --constraints is supplied;
  * actual nonmissing cells are sampled uniformly (equivalent to upstream's
    rejection sampling, but without repeatedly selecting missing cells);
  * missing values are excluded from replacement domains;
  * --beta correctly weights successive unique domain values by rank^-beta;
    the upstream implementation does not increment rank per unique value;
  * numbers are recognized from the CSV column content, preserving CSV strings
    and literal number formatting; date-looking strings receive string typos;
  * optional --unique-cells / --force-change provide stricter corruption.
"""

from __future__ import print_function

import argparse
import bisect
import csv
from decimal import Decimal, InvalidOperation
from pathlib import Path
import random
import re
import string
import sys

DEFAULT_MISSING = ('', '-1.#IND', '1.#QNAN', '1.#IND', '-1.#QNAN',
                   '#N/A N/A', '#N/A', 'N/A', 'n/a', '#NA', 'NULL', 'null',
                   'NaN', '-NaN', 'nan', '-nan')


class DomainSampler(object):
    """Weighted sampling over the unmodified active domain of one column."""

    def __init__(self, values, beta):
        # dict.fromkeys preserves first appearance order in Python 3.7+.
        self.values = list(dict.fromkeys(values))
        if not self.values:
            raise ValueError('Cannot sample from an empty active domain.')
        self.beta = beta
        self.index = {v: i for i, v in enumerate(self.values)}
        self.weights = [1.0 / ((i + 1) ** beta)
                        for i in range(len(self.values))]
        self.cumulative = []
        total = 0.0
        for weight in self.weights:
            total += weight
            self.cumulative.append(total)
        self.total = total

    def sample(self, rng, current=None, force_different=False):
        """Return a value, or None if no distinct domain alternative exists."""
        size = len(self.values)
        if force_different and current in self.index:
            if size == 1:
                return None
            index = self.index[current]
            if self.beta == 0:
                pick = rng.randrange(size - 1)
                return self.values[pick if pick < index else pick + 1]
            excluded_weight = self.weights[index]
            rest = self.total - excluded_weight
            if rest <= 0.0:
                return None
            position = rng.random() * rest
            left_mass = self.cumulative[index] - excluded_weight
            if position >= left_mass:
                position += excluded_weight
            return self.values[bisect.bisect_right(self.cumulative, position)]
        if self.beta == 0:
            return self.values[rng.randrange(size)]
        pick = rng.random() * self.total
        return self.values[bisect.bisect_right(self.cumulative, pick)]


def is_integer_column(values):
    return bool(values) and all(re.fullmatch(r'[+-]?\d+', s) for s in values)


def is_float_column(values):
    if not values:
        return False
    # Columns may mix integral-looking values ('2') and decimal values ('2.5').
    # Scientific notation / dates stay strings rather than alter formatting.
    number_pattern = re.compile(r'[+-]?(?:\d+|\d+\.\d*|\.\d+)')
    return all(number_pattern.fullmatch(s) for s in values) and any('.' in s for s in values)


def infer_kinds(rows, col_indices, missing):
    kinds = {}
    for col in col_indices:
        nonmissing = [row[col] for row in rows if row[col] not in missing]
        if is_integer_column(nonmissing):
            kinds[col] = 'integer'
        elif is_float_column(nonmissing):
            kinds[col] = 'float'
        else:
            kinds[col] = 'string'
    return kinds


def typo_value(value, kind, rng):
    if kind == 'string':
        return value + rng.choice(string.ascii_letters)
    digit_positions = [pos for pos, char in enumerate(value) if '0' <= char <= '9']
    if not digit_positions:
        return value + rng.choice(string.ascii_letters)
    at = rng.choice(digit_positions)
    digit = int(value[at])
    delta = rng.choice((-1, 1))
    return value[:at] + str((digit + delta) % 10) + value[at + 1:]


def parse_items(values):
    """Accept --seed 1 2, --seed 1,2, or repeated flag invocations."""
    if not values:
        return []
    result = []
    for group in values:
        for token in group:
            for part in token.split(','):
                item = part.strip()
                if item:
                    result.append(item)
    return result


def unique_in_order(items):
    return list(dict.fromkeys(items))


def parse_levels(args, parser):
    tokens = parse_items(args.noise_level) or ['1']
    levels = []
    seen = set()
    for token in tokens:
        try:
            val = Decimal(token)
        except InvalidOperation:
            parser.error('Invalid --noise-level: {!r}'.format(token))
        if not val.is_finite() or val < 0 or val > 100:
            parser.error('--noise-level must be a percentage between 0 and 100: ' + token)
        if val in seen:
            continue
        seen.add(val)
        levels.append(val)
    return levels


def level_label(level):
    """5% -> 5, 1% -> 1, 0.5% -> 05, 0.05% -> 005, 1.5% -> 1p5."""
    normalized = format(level.normalize(), 'f')
    if level == level.to_integral_value():
        return str(int(level))
    if level < 1:
        return normalized.replace('.', '')
    return normalized.replace('.', 'p')


def read_csv(path, encoding, delimiter):
    with path.open('r', encoding=encoding, newline='') as stream:
        reader = csv.reader(stream, delimiter=delimiter)
        try:
            header = next(reader)
        except StopIteration:
            raise ValueError('Input CSV is empty.')
        if not header or any(not h for h in header):
            raise ValueError('CSV must have nonempty column headers.')
        if len(set(header)) != len(header):
            raise ValueError('Duplicate CSV column headers are not supported.')
        records = []
        for line, row in enumerate(reader, 2):
            if len(row) != len(header):
                raise ValueError('CSV record around line {} has {} cells; expected {}.'
                                 .format(line, len(row), len(header)))
            records.append(row)
    if not records:
        raise ValueError('The CSV has a header but no data rows.')
    return header, records


def resolve_columns(args, header, encoding):
    included = parse_items(args.columns)
    if included and args.constraints:
        raise ValueError('Use --columns or --constraints, not both.')
    if args.constraints:
        dc_file = Path(args.constraints)
        text = dc_file.read_text(encoding=encoding)
        # Match whole attribute names, not substrings (e.g. Sex vs SexCode).
        # DC formats commonly use t1.Attribute/t2.Attribute.
        selected = []
        for name in header:
            aliases = [name, name.replace(' ', '_')]
            if any(re.search(r'(?<!\w)' + re.escape(alias) + r'(?!\w)', text)
                   for alias in aliases):
                selected.append(name)
    elif included:
        selected = unique_in_order(included)
    else:
        selected = list(header)
    excluded = set(parse_items(args.exclude_columns))
    bad = (set(selected) | excluded) - set(header)
    if bad:
        raise ValueError('Unknown columns: {}. Available columns: {}'.format(
            ', '.join(sorted(bad)), ', '.join(header)))
    selected_set = set(selected) - excluded
    columns = [i for i, name in enumerate(header) if name in selected_set]
    if not columns:
        raise ValueError('No eligible columns. Check --columns/--constraints/--exclude-columns.')
    return columns


def make_eligibility(rows, columns, missing, beta):
    """Precompute original domains and random-access mapping to valid cells."""
    valid_rows, included_columns, cumul, domains = [], [], [], {}
    total = 0
    for col in columns:
        values = []
        eligible = []
        has_missing = False
        for i, row in enumerate(rows):
            val = row[col]
            if val in missing:
                has_missing = True
            else:
                values.append(val)
                eligible.append(i)
        if not eligible:
            continue
        # range avoids one integer object per row for columns without NAs.
        valid_rows.append(eligible if has_missing else range(len(rows)))
        included_columns.append(col)
        domains[col] = DomainSampler(values, beta)
        total += len(eligible)
        cumul.append(total)
    if total == 0:
        raise ValueError('All eligible columns contain only missing values.')
    return included_columns, valid_rows, cumul, domains, total


def run_one(original, level, seed, kinds, eligibility, typo_prob,
            unique_cells, force_change):
    columns, valid_rows, offsets, domains, eligible_total = eligibility
    nrows = len(original)
    ncols = len(original[0])
    total_cells = nrows * ncols
    attempts = int(Decimal(total_cells) * level / Decimal(100))
    if unique_cells and attempts > eligible_total:
        raise ValueError('Cannot target {} distinct cells: only {} eligible cells. '
                         'Reduce --noise-level or omit --unique-cells.'
                         .format(attempts, eligible_total))
    rng = random.Random(seed)
    rows = [row[:] for row in original]
    targets = (rng.sample(range(eligible_total), attempts) if unique_cells
               else (rng.randrange(eligible_total) for _ in range(attempts)))
    touched = set()
    typo_count = 0
    replacement_count = 0
    fallback_count = 0
    noop_count = 0
    for cell in targets:
        position = bisect.bisect_right(offsets, cell)
        col = columns[position]
        previous_offset = offsets[position - 1] if position else 0
        row_idx = valid_rows[position][cell - previous_offset]
        old = rows[row_idx][col]
        if rng.random() < typo_prob:
            new = typo_value(old, kinds[col], rng)
            typo_count += 1
        else:
            new = domains[col].sample(rng, old, force_different=force_change)
            replacement_count += 1
            if new is None:
                # A constant column has no alternative active-domain value.
                # For --force-change, fall back to the typo mechanism.
                new = typo_value(old, kinds[col], rng)
                fallback_count += 1
        if new == old:
            noop_count += 1
        rows[row_idx][col] = new
        touched.add((row_idx, col))
    changed = sum(original[i][j] != rows[i][j] for i, j in touched)
    stats = {
        'seed': seed, 'noise_level_percent': str(level),
        'attempts': attempts, 'eligible_cells': eligible_total,
        'total_cells': total_cells, 'unique_targeted_cells': len(touched),
        'changed_cells': changed,
        'changed_percent_total': 100.0 * changed / total_cells,
        'typo_attempts': typo_count,
        'domain_attempts': replacement_count,
        'replacement_fallbacks': fallback_count,
        'no_op_attempts': noop_count,
    }
    return rows, stats


def output_paths(args, levels, seeds, input_path):
    outputs = []
    out = Path(args.out) if args.out else None
    total = len(levels) * len(seeds)
    if out is None:
        folder = input_path.parent
        for level in levels:
            for seed in seeds:
                outputs.append(folder / '{}_rnoise_{}_{}.csv'.format(
                    input_path.stem, level_label(level), seed))
    elif out.suffix.lower() == '.csv' and not out.is_dir():
        for level in levels:
            for seed in seeds:
                if total == 1:
                    outputs.append(out)
                else:
                    outputs.append(out.with_name('{}_rnoise_{}_{}{}'.format(
                        out.stem, level_label(level), seed, out.suffix)))
    else:
        folder = out
        for level in levels:
            for seed in seeds:
                outputs.append(folder / '{}_rnoise_{}_{}.csv'.format(
                    input_path.stem, level_label(level), seed))
    return outputs


def write_csv(path, header, rows, encoding, delimiter):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding=encoding, newline='') as stream:
        writer = csv.writer(stream, delimiter=delimiter, lineterminator='\n')
        writer.writerow(header)
        writer.writerows(rows)


def build_parser():
    parser = argparse.ArgumentParser(
        description='Inject DPMeasures-style R-noise into CSV files (Python 3.7+).',
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument('--data', required=True, help='Input CSV path.')
    parser.add_argument('--out', default=None,
                        help='Output CSV for a single run, or a directory. With '
                        'multiple runs and .csv, suffixes are appended.')
    parser.add_argument('--seed', nargs='+', action='append', metavar='SEED',
                        help='One or more integer seeds (space/comma separated); default 42.')
    parser.add_argument('--noise-level', nargs='+', action='append', metavar='PERCENT',
                        help='One or more percentages, e.g. 0.5 1 5; default 1.')
    parser.add_argument('--typo-prob', type=float, default=0.5,
                        help='Chance of the typo mechanism (else active-domain replacement).')
    parser.add_argument('--beta', type=float, default=0.0,
                        help='Zipf exponent for first-seen active-domain values (0 = uniform).')
    parser.add_argument('--columns', nargs='+', action='append', metavar='NAME',
                        help='Eligible column names; default ALL columns.')
    parser.add_argument('--constraints', default=None,
                        help='Optional DC text file: restrict noise to columns mentioned in it.')
    parser.add_argument('--exclude-columns', nargs='+', action='append', metavar='NAME',
                        help='Do not corrupt these columns (e.g. record identifiers).')
    parser.add_argument('--unique-cells', action='store_true',
                        help='Select distinct target cells without replacement (not original R-noise).')
    parser.add_argument('--force-change', action='store_true',
                        help='Never replace a value with itself; fall back to typo when needed.')
    parser.add_argument('--encoding', default='utf-8-sig',
                        help='Input CSV (and constraints file) encoding, e.g. cp1252.')
    parser.add_argument('--output-encoding', default='utf-8',
                        help='Output CSV encoding.')
    parser.add_argument('--delimiter', default=',', help='Input/output CSV separator.')
    parser.add_argument('--missing-values', default=None,
                        help='Comma-separated missing markers, e.g. NA,NULL; empty is always missing. '
                        'By default uses DPMeasures-like NA markers.')
    parser.add_argument('--report', default=None,
                        help='Optional summary CSV containing one row per output.')
    parser.add_argument('--overwrite', action='store_true',
                        help='Allow replacement of existing output/report files.')
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 0 <= args.typo_prob <= 1:
        parser.error('--typo-prob must be between 0 and 1.')
    if args.beta < 0 or not (args.beta < float('inf')):
        parser.error('--beta must be a finite number >= 0.')
    if len(args.delimiter) != 1:
        parser.error('--delimiter must be exactly one character.')
    raw_seeds = parse_items(args.seed) or ['42']
    try:
        seeds = unique_in_order([int(s) for s in raw_seeds])
    except ValueError:
        parser.error('--seed must contain integer values.')
    levels = parse_levels(args, parser)
    input_path = Path(args.data)
    if not input_path.is_file():
        parser.error('Input file does not exist: {}'.format(input_path))
    try:
        header, original = read_csv(input_path, args.encoding, args.delimiter)
        cols = resolve_columns(args, header, args.encoding)
        missing = (set(DEFAULT_MISSING) if args.missing_values is None else
                   set(part.strip() for part in args.missing_values.split(',')))
        missing.add('')
        kinds = infer_kinds(original, cols, missing)
        eligibility = make_eligibility(original, cols, missing, args.beta)
        output_files = output_paths(args, levels, seeds, input_path)
        report_path = Path(args.report) if args.report else None
        planned = list(output_files) + ([report_path] if report_path else [])
        resolved = [path.resolve() for path in planned]
        if len(set(resolved)) != len(resolved):
            raise ValueError('Output paths collide. Change --out/--report.')
        if input_path.resolve() in resolved:
            raise ValueError('An output path would overwrite the input dataset.')
        if not args.overwrite:
            existing = [str(path) for path in planned if path.exists()]
            if existing:
                raise ValueError('Output already exists (use --overwrite): ' +
                                 ', '.join(existing))
        count = len(original) * len(header)
        selected = [header[c] for c in eligibility[0]]
        print('Input: {} ({} rows x {} columns = {} cells)'.format(
            input_path, len(original), len(header), count))
        print('Eligible columns ({}): {}'.format(len(selected), ', '.join(selected)))
        print('Nonmissing eligible cells: {}'.format(eligibility[-1]))
        summaries = []
        for i, level in enumerate(levels):
            for j, seed in enumerate(seeds):
                idx = i * len(seeds) + j
                result, stats = run_one(
                    original, level, seed, kinds, eligibility,
                    args.typo_prob, args.unique_cells, args.force_change)
                dest = output_files[idx]
                write_csv(dest, header, result, args.output_encoding, args.delimiter)
                stats['output'] = str(dest)
                summaries.append(stats)
                print('  {} | {}% seed {} | attempts {} | changed {} '
                      '({:.4f}% of ALL cells) | distinct targets {}'.format(
                          dest, level, seed, stats['attempts'],
                          stats['changed_cells'], stats['changed_percent_total'],
                          stats['unique_targeted_cells']))
        if report_path:
            write_csv(report_path, list(summaries[0].keys()),
                      [[str(row[k]) for k in summaries[0]] for row in summaries],
                      args.output_encoding, ',')
            print('Summary report: {}'.format(report_path))
        return 0
    except (ValueError, OSError, UnicodeError, csv.Error, OverflowError) as exc:
        print('ERROR: {}'.format(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
