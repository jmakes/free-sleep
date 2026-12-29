"""
This script calibrates sensor thresholds by analyzing historical raw data to establish a baseline
for sleep detection using piezoelectric and capacitance sensors.

Key functionalities:
- Loads raw `.RAW` sensor data for a specified time range and bed side.
- Processes piezoelectric sensor data to detect presence using signal thresholds.
- Analyzes capacitance sensor data to create a baseline for occupancy detection.
- Identifies a baseline period and saves the capacitance sensor baseline for future reference.
- Optimized for memory efficiency using garbage collection (`gc`).

Usage:
Run the script with required parameters:
    /home/dac/venv/bin/python calibrate_sensor_thresholds.py --side=left --start_time="YYYY-MM-DD HH:MM:SS" --end_time="YYYY-MM-DD HH:MM:SS"
    cd /home/dac/free-sleep/biometrics/sleep_detection && /home/dac/venv/bin/python -B analyze_sleep.py --side=left --start_time="2025-08-07 04:00:00" --end_time="2025-08-07 15:00:00"
"""

import sys
import platform

import json
import gc
import os
import traceback
from argparse import ArgumentParser, Namespace
import numpy as np
from datetime import datetime, timezone

sys.path.append(os.getcwd())

if platform.system().lower() == 'linux':
    FOLDER_PATH = '/persistent/'
    sys.path.append('/home/dac/free-sleep/biometrics/')

from get_logger import get_logger
# This must run before the other local import in order to set up the logger
logger = get_logger('sleep-analyzer')

from sleep_detector import detect_sleep, detect_movement
from resource_usage import get_memory_usage_unix, get_available_memory_mb
from biometrics_helpers import validate_datetime_utc
from service_health import update_health, is_biometrics_enabled
from snore.persist import detect_snore
from persist_sleep_score import persist_sleep_scores



def _parse_args() -> Namespace:
    # Argument parser setup
    parser = ArgumentParser(description="Process presence intervals with UTC datetime.")

    # Named arguments with default values if needed
    parser.add_argument(
        "--side",
        choices=["left", "right"],
        required=True,
        help="Side of the bed to process (left or right)."
    )
    parser.add_argument(
        "--start_time",
        type=validate_datetime_utc,
        required=True,
        help="Start time in UTC format 'YYYY-MM-DD HH:MM:SS'."
    )
    parser.add_argument(
        "--end_time",
        type=validate_datetime_utc,
        required=True,
        help="End time in UTC format 'YYYY-MM-DD HH:MM:SS'."
    )

    # Parse arguments
    args = parser.parse_args()

    # Validate that start_time is before end_time
    if args.start_time >= args.end_time:
        raise ValueError("--start_time must be earlier than --end_time")
    return args


if __name__ == "__main__":
    try:
        if not is_biometrics_enabled():
            logger.info('Not analyzing sleep, biometrics is disabled')

        logger.debug(f"START Free Memory: {get_available_memory_mb()} MB")
        logger.debug(f"START Memory Usage: {get_memory_usage_unix():.2f} MB")

        if logger.env == 'prod':
            args = _parse_args()
        else:
            # Local debug window. Point RAW_DATA_FOLDER at a directory of .RAW files.
            date = '2025-01-20'
            FOLDER_PATH = os.environ.get('RAW_DATA_FOLDER') or os.path.abspath(
                os.path.join(os.path.dirname(__file__), '..', '..', 'server', 'free-sleep-data')
            )
            args = Namespace(
                side="right",
                start_time=datetime.strptime(f'{date} 07:00:00', '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc),
                end_time=datetime.strptime(f'{date} 15:00:00', '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc),
            )

        job_key = f'analyzeSleep{args.side.capitalize()}'
        update_health(job_key, 'started', '')

        if get_available_memory_mb() < 400:
            message = 'Available memory is too little, exiting...'
            update_health(job_key, 'failed', message)
            raise MemoryError(message)

        merged_df, sleep_count = detect_sleep(
            args.side,
            args.start_time,
            args.end_time,
            FOLDER_PATH
        )

        # Snapshot diagnostics BEFORE movement
        occupied_col = f'final_{args.side}_occupied'
        occupied_rows = (
            int((merged_df[occupied_col] == 2).sum())
            if occupied_col in merged_df.columns
            else 0
        )
        occupancy_mode = merged_df.attrs.get('occupancy_mode', 'unknown')
        recalibrate_hint = merged_df.attrs.get('recalibrate_hint', '') or ''
        diag_summary = merged_df.attrs.get('presence_diagnostics_summary', '') or ''
        piezo_floor = merged_df.attrs.get('piezo_floor')
        cap_threshold = merged_df.attrs.get('cap_threshold')

        detect_movement(args.side, merged_df)

        # Additive snore heuristic on RAW piezo (does not alter presence/vitals).
        try:
            snore_result = detect_snore(
                args.side,
                args.start_time,
                args.end_time,
                FOLDER_PATH,
            )
            nights = snore_result.get('nights') or []
            scored = [n for n in nights if n.get('ok')]
            if scored:
                totals = ', '.join(
                    f"id={n.get('id')}:{n.get('snore_minutes')}m"
                    for n in scored
                )
                logger.info(f'Snore heuristic persisted for {args.side}: {totals}')
            elif nights:
                logger.warning(f'Snore heuristic ran but no successful nights for {args.side}')
            else:
                logger.info(f'Snore heuristic: nothing to score for {args.side}')
        except Exception as snore_error:
            logger.error(f'Snore heuristic failed (non-fatal): {snore_error}')


        # sleep_score_v1 from vitals/movement/presence (mirrors Sleep UI formula).
        try:
            score_result = persist_sleep_scores(args.side, args.start_time, args.end_time)
            scored = [n for n in (score_result.get('nights') or []) if n.get('ok')]
            if scored:
                totals = ', '.join(
                    f"id={n.get('id')}:{n.get('sleep_score_v1')}"
                    for n in scored
                )
                logger.info(f'sleep_score_v1 persisted for {args.side}: {totals}')
            else:
                logger.info(f'sleep_score_v1: nothing to score for {args.side}')
        except Exception as score_error:
            logger.error(f'sleep_score_v1 failed (non-fatal): {score_error}')


        thresh_bits = []
        if piezo_floor is not None:
            thresh_bits.append(f'piezo_floor={int(piezo_floor):,}')
        if cap_threshold is not None:
            thresh_bits.append(f'cap_max_z={cap_threshold}')
        thresh_str = f' [{", ".join(thresh_bits)}]' if thresh_bits else ''

        if sleep_count > 0:
            finish_msg = (
                f'Finished analyzing {args.side}: saved {sleep_count} sleep record(s) '
                f'(mode={occupancy_mode}){thresh_str}'
            )
        elif occupied_rows == 0:
            finish_msg = (
                f'No occupancy on {args.side} (mode={occupancy_mode}){thresh_str}. '
                f'Empty bed or sensors offline — check biometrics stream / RAW files.'
            )
        else:
            finish_msg = (
                f'Occupancy on {args.side} ({occupied_rows:,} samples, mode={occupancy_mode})'
                f'{thresh_str} but no sleep period >3h with gaps ≤15m.'
            )
        if diag_summary:
            finish_msg = f'{finish_msg} | {diag_summary}'
        if recalibrate_hint:
            finish_msg = f'{finish_msg} | {recalibrate_hint}'

        update_health(job_key, 'healthy', finish_msg)
        if sleep_count == 0 or recalibrate_hint:
            logger.warning(finish_msg)

        logger.debug(f"END Memory Usage: {get_memory_usage_unix():.2f} MB")
        logger.debug(f"END Free Memory: {get_available_memory_mb()} MB")
    except KeyboardInterrupt:
        logger.info('Keyboard interrupt signal received, exiting...')
        update_health(job_key, 'failed', 'Interrupted')
    except Exception as error:
        logger.error(error)
        stack = traceback.format_exc()
        logger.error(stack)
        logger.error('Error analyzing sleep, exiting...')
        update_health(job_key, 'failed', repr(error))

