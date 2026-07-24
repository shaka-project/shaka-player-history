#!/usr/bin/env python3

# Shaka Player History Live Stream
#
# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Monitor shaka-player-history encoder speed and other events."""

import argparse
import json
import re
import select
import systemd.journal


UNIT_NAME = 'shaka-player-history.service'


def main():
  parser = argparse.ArgumentParser(
      description=__doc__,
      formatter_class=argparse.ArgumentDefaultsHelpFormatter)
  parser.add_argument('-n', '--number', type=int,
          default=100,
          help='How many recent logs to show (0 == all)')
  parser.add_argument('--follow', '-f', action='store_true', default=False,
          help='Show the most recent logs, then wait for new logs.')
  args = parser.parse_args()

  j = systemd.journal.Reader()
  j.add_match(_SYSTEMD_UNIT=UNIT_NAME)
  j.add_disjunction()
  j.add_match(UNIT=UNIT_NAME)

  # Tracks the instantaneous encoder speed across successive log entries.
  tracker = InstantSpeedTracker()

  if args.number == 0:
    # Show everything: start at the very beginning of the journal.
    j.seek_head()
  else:
    # Seek to |number| before the end, with respect to our filters.  This
    # happens iteratively so we can run our filters on each entry.
    j.seek_tail()
    seeked = 0
    while seeked <= args.number:
      raw_log = j.get_previous()
      if not raw_log:
        # We've reached the start of the journal; there are fewer than
        # |number| matching entries.  Without this, get_previous() keeps
        # returning an empty entry forever and the loop never ends.
        break
      if parse_log(raw_log) is not None:
        seeked += 1

  flush_logs(j, tracker)

  # If we're following, we use select.poll to wait for new events.
  if args.follow:
    p = select.poll()
    p.register(j, j.get_events())

    try:
      while True:
        p.poll()
        flush_logs(j, tracker)
    except KeyboardInterrupt:
      pass


def flush_logs(j, tracker):
  for raw_log in j:
    log = parse_log(raw_log)
    if log:
      # Compute the instantaneous speed from consecutive progress entries and
      # drop the raw media time, which was only needed for that calculation.
      if 'TIME' in log:
        log['INSTANT'] = tracker.update(log['TS'], log.pop('TIME'))
      log['TS'] = format_timestamp(log['TS'])
      print(log)


def format_timestamp(ts):
  return ts.isoformat()


def parse_log(log):
  if log.get('UNIT') == UNIT_NAME:
    # This is init logging about our service.
    parsed = parse_init_log(log)
  else:
    # This is a log from our service itself.
    parsed = parse_unit_log(log)

  # Could be None to indicate a log we're skipping.
  if parsed:
    return parsed


def parse_init_log(log):
  if 'JOB_TYPE' in log:
    return {
      'TS': log['__REALTIME_TIMESTAMP'],
      'JOB_TYPE': log['JOB_TYPE'],
      'MESSAGE': log['MESSAGE'],
    }
  return None


def parse_unit_log(log):
  parsed = {
    'TS': log['__REALTIME_TIMESTAMP'],
  }

  message = log['MESSAGE']
  # Using .* to match the last possible instance in the line
  match_speed = re.search(r'.*speed=\s*([0-9.]+)x', message)
  match_configs = re.search(r'Configs: (.*)', message)

  if match_speed:
    # This is ffmpeg's own speed field: a lifetime average of output produced
    # over wall clock elapsed since ffmpeg started.  It should sit at 1.0 for a
    # healthy live stream and can only drift slowly, so it hides brief stalls.
    parsed['SPEED'] = float(match_speed.group(1))

    # The output media position from the same progress line, in seconds.  We
    # difference this against the wall clock to derive an instantaneous speed
    # that reacts immediately to a stall.  Hours are unbounded (e.g. 631:12:31)
    # and can briefly be negative right after ffmpeg starts.
    match_time = re.search(
        r'time=\s*(-?)(\d+):(\d\d):(\d\d(?:\.\d+)?)', message)
    if match_time:
      sign = -1 if match_time.group(1) else 1
      hours = int(match_time.group(2))
      minutes = int(match_time.group(3))
      seconds = float(match_time.group(4))
      parsed['TIME'] = sign * (hours * 3600 + minutes * 60 + seconds)
  elif match_configs:
    parsed['CONFIGS'] = json.loads(match_configs.group(1))
  elif 'Fast-forward' in message:
    parsed['LOOP'] = True
    parsed['NEW_COMMITS'] = True
  elif 'Already up to date' in message:
    parsed['LOOP'] = True
    parsed['NEW_COMMITS'] = False
  else:
    return None

  return parsed


class InstantSpeedTracker(object):
  """Derives an instantaneous encoder speed from successive progress entries.

  ffmpeg's own speed field is a lifetime average, so once output stalls it
  decays only gradually and a total outage looks like a gentle decline.  By
  differencing the output media time against the journal wall clock between
  consecutive entries, we get a speed that drops to ~0 the moment output stops.
  """

  def __init__(self):
    # The wall clock timestamp and output media time of the previous entry.
    self._prev_ts = None
    self._prev_time = None

  def update(self, ts, media_time):
    """Record one progress entry and return the instantaneous speed, or None.

    Returns None when there's no usable previous entry to compare against: the
    first entry we see, or right after a restart, where the media time resets
    and the delta would be negative.
    """
    instant = None

    if self._prev_ts is not None:
      wall_delta = (ts - self._prev_ts).total_seconds()
      media_delta = media_time - self._prev_time
      # A negative media delta means ffmpeg restarted and reset its clock; a
      # non-positive wall delta means two entries share a timestamp.  Neither
      # yields a meaningful rate.
      if wall_delta > 0 and media_delta >= 0:
        instant = round(media_delta / wall_delta, 3)

    self._prev_ts = ts
    self._prev_time = media_time
    return instant


if __name__ == '__main__':
  main()
