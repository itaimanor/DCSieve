#!/usr/bin/env python
# -*- coding: utf-8 -*-
from __future__ import print_function

import csv
import hashlib
import json
import logging
import os
import re
import shutil


def parse_csv_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        groups = value
    else:
        groups = [value]
    out = []
    for group in groups:
        for item in str(group).split(','):
            item = item.strip()
            if item:
                out.append(item)
    return out


def parse_key_value_csv(value):
    out = {}
    for item in parse_csv_list(value):
        if ':' not in item:
            raise ValueError("Expected key:value, got {!r}".format(item))
        key, val = item.split(':', 1)
        out[key.strip()] = val.strip()
    return out


def parse_int_ranges(value):
    out = []
    seen = set()
    for token in parse_csv_list(value):
        if '-' in token:
            a, b = token.split('-', 1)
            a, b = int(a), int(b)
            step = 1 if b >= a else -1
            vals = range(a, b + step, step)
        else:
            vals = [int(token)]
        for x in vals:
            if x not in seen:
                seen.add(x); out.append(x)
    return out


def parse_ks(value, pool_size):
    out = []
    for token in parse_csv_list(value):
        if token.lower() == 'all':
            k = int(pool_size)
        else:
            k = int(token)
        if k <= 0:
            raise ValueError('Subset sizes must be positive: {}'.format(token))
        k = min(k, int(pool_size))
        if k not in out:
            out.append(k)
    return out


def normalize_choice_list(value, allowed, all_values=None, label='choice'):
    allowed = list(allowed)
    expanded = []
    for token in parse_csv_list(value):
        t = token.lower()
        if t == 'all':
            vals = list(all_values or allowed)
        else:
            vals = [t]
        for v in vals:
            if v not in allowed:
                raise ValueError('Unknown {} {!r}. Allowed: {}'.format(label, v, ','.join(allowed)))
            if v not in expanded:
                expanded.append(v)
    return expanded


def safe_name(text, max_len=90):
    value = re.sub(r'[^A-Za-z0-9_\-]+', '_', str(text))
    value = re.sub(r'_+', '_', value).strip('_')
    return (value or 'run')[:max_len]


def ensure_dir(path):
    if not os.path.isdir(path):
        os.makedirs(path)
    return path


def prepare_output_dir(path, override=False):
    path = os.path.abspath(path)
    if os.path.exists(path):
        if override:
            shutil.rmtree(path)
        elif os.listdir(path):
            raise RuntimeError('Output folder exists and is not empty: {}. Use --override.'.format(path))
    ensure_dir(path)
    return path


def write_json(path, obj):
    ensure_dir(os.path.dirname(os.path.abspath(path)))
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(obj, f, indent=2, sort_keys=True, default=str)


def write_csv(path, rows, fieldnames=None):
    ensure_dir(os.path.dirname(os.path.abspath(path)))
    rows = list(rows)
    if fieldnames is None:
        fieldnames = []
        seen = set()
        for row in rows:
            for key in row.keys():
                if key not in seen:
                    seen.add(key); fieldnames.append(key)
    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction='ignore')
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def file_sha256(path, chunk_size=1024 * 1024):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def stable_hash(parts, length=16):
    payload = '\x1f'.join(str(x) for x in parts).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()[:length]


def compact_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), default=str)


def safe_ratio(numer, denom, zero_value=0.0):
    numer = float(numer or 0.0); denom = float(denom or 0.0)
    return float(zero_value) if denom == 0.0 else numer / denom


def configure_logging(verbose, log_path=None):
    level = logging.WARNING if verbose <= 0 else logging.INFO if verbose == 1 else logging.DEBUG
    root = logging.getLogger()
    root.handlers[:] = []
    root.setLevel(level)
    formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%H:%M:%S')
    sh = logging.StreamHandler(); sh.setLevel(level); sh.setFormatter(formatter); root.addHandler(sh)
    if log_path:
        fh = logging.FileHandler(log_path, mode='w', encoding='utf-8')
        fh.setLevel(logging.DEBUG); fh.setFormatter(formatter); root.addHandler(fh)
