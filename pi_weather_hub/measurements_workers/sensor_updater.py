# sensor_updater.py
# Copyright (C) 2020  Francisco de los Ríos Navarrete
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Lesser General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this program. If not, see
# <https://www.gnu.org/licenses/>.
"""Module container for the SensorUpdater class."""

# stdlib
import csv
import datetime
import os
import time
import sys
import traceback

# pip
import board
import busio
import adafruit_sht31d
import numpy as np

# app modules
from measurements_workers.measurements_modules import _i2c_recovery

# MODULE_VARIABLES
CSV_PATH = "./measurements_workers/measurements_resources/local_measurements.csv"
FAST_UPDATE_PERIOD = 10
PLOT_UPDATE_PERIOD = 15*60

# Sensor reading and recovery
MAX_READ_ATTEMPTS = 3
RETRY_DELAY = 0.25
TEMPERATURE_RANGE = (-40.0, 125.0)                  # SHT31-D datasheet limits
HUMIDITY_RANGE = (0.0, 100.0)

# The sensor ignores a single-shot command that arrives too soon after
# the previous reading and answers "no data": 0x0000 with a *valid* CRC,
# followed by 0xFF padding whose CRC does not match, which is what
# adafruit_sht31d reports as "CRC mismatch". Nothing is corrupted; the
# reply is simply empty. Measured on this hardware: a 2 ms gap fails
# every time, 5 ms succeeds every time.
#
# In 'Single' mode the library never reuses its cache (_read() always
# calls _data()), so reading .temperature and then .relative_humidity
# starts two whole measurements separated only by interpreter overhead,
# measured at 0.73-0.87 ms. The gap has to be opened up here.
MEASUREMENT_SPACING = 0.02                          # 4x the measured 5 ms cliff

# Recovery escalation, counted in consecutive failed update cycles
# (one cycle is FAST_UPDATE_PERIOD seconds). Each step is first tried
# at _AFTER cycles, then retried every _EVERY cycles.
#
# Neither step has ever repaired anything here, and neither was ever
# meant to address the spacing bug above. They are kept because they
# cover two genuine I2C failure modes that survive closing and
# reopening the device node: a slave left holding SDA low, and a wedged
# controller. Their log lines report that the action completed, not
# that the sensor came back; only a later reading proves that.
BUS_CLEAR_AFTER = 3                                 # ~30 s
BUS_CLEAR_EVERY = 30                                # ~5 min
DRIVER_REBIND_AFTER = 30                            # ~5 min
DRIVER_REBIND_EVERY = 90                            # ~15 min

# An outage lasts for thousands of cycles, so failures are logged in
# detail once and summarised from then on.
LOG_EVERY_N_FAILURES = 30                           # ~5 min


class SensorUpdater():
    """
    The SensorUpdater object is a multiprocessing oriented class which
    will periodically measure and store ambient temperature and relative
    humidity from a Adafruit SHT31-D sensor.

    A failed reading is retried, and repeated failures escalate through
    a recovery ladder (rebuild the bus, clear the bus, rebind the kernel
    driver) rather than being silently replaced by the previous value.

    ...

    Attributes
    ----------
    sensor_variables : multiprocessing.Manager().Dict()
        Formatted data fetched from the sensor.
    sensor_stadistics : multiprocessing.Manager().Dict()
        Various stadistic values (current, max. and min. temperature
        and humidity values in last 24 hours), plus sensor health.
    sensor_ready : multiprocessing.Manager().Event()
        Event used to signal that data that has been fetched
        successfully for plot representation.
    fast_sensor_ready : multiprocessing.Manager().Event()
        Event used to signal that data that has been fetched
        successfully for temperature and humidity labels fast update.
    sensor_lock : multiprocessing.Manager().Lock()
        Lock used to prevent coordination issues.

    Methods
    -------
    run():
        Fetches and updates data periodically.
    """

    def __init__(self, sensor_shared):
        """
        Construct all the necessary attributes for the SensorUpdater
        object.

        Parameters
        ----------
            sensor_shared : object
                Manager object containing the shared variables.
        """
        self.sensor_variables = sensor_shared.sensor_variables
        self.sensor_stadistics = sensor_shared.sensor_stadistics
        self.sensor_ready = sensor_shared.sensor_ready
        self.fast_sensor_ready = sensor_shared.fast_sensor_ready
        self.sensor_lock = sensor_shared.sensor_lock

        self._i2c = None
        self._sensor = None
        self._consecutive_failures = 0
        self._last_success = None

    def run(self):
        """Fetch and update data periodically."""
        last_plot_update = -1000
        while True:
            try:
                if time.time() > last_plot_update + PLOT_UPDATE_PERIOD:
                    if self._plot_update_cycle():
                        last_plot_update = time.time()
                else:
                    self._fast_update_cycle()
            except Exception:
                # A worker that dies here stays dead until the Pi is
                # rebooted, so no failure may escape this loop.
                self._log("unhandled error in update cycle")
                traceback.print_exc(file=sys.stderr)
                sys.stderr.flush()
                self._close_bus()
            time.sleep(FAST_UPDATE_PERIOD)

    def _plot_update_cycle(self):
        # Returns True only if a new reading was actually stored, so a
        # failed cycle is retried on the next pass instead of waiting
        # another PLOT_UPDATE_PERIOD.
        previous_sensor_data = self._read_csv(CSV_PATH)
        current_reading = self._read_sensor()

        if current_reading is None:
            self._on_failed_cycle()
            # Republish the history unchanged. Inventing a reading would
            # write a fake value into a file that feeds the plots.
            sensor_data = previous_sensor_data
        else:
            self._on_successful_cycle()
            sensor_data = self._combine_and_filter_data(current_reading, previous_sensor_data)
            self._save_data_to_csv(CSV_PATH, sensor_data)

        if not sensor_data:
            self._log("no readings available yet, skipping update")
            return False

        np_sensor_data = np.array(sensor_data).T
        with self.sensor_lock:
            self.sensor_variables['Timestamp'] = np_sensor_data[0, :].tolist()
            self.sensor_variables['Temperature'] = np_sensor_data[1, :].astype(float).tolist()
            self.sensor_variables['Humidity'] = np_sensor_data[2, :].astype(float).tolist()
            self._process_stadistics()
            self._publish_health()
            self.sensor_ready.set()
            self.fast_sensor_ready.set()

        return current_reading is not None

    def _fast_update_cycle(self):
        sensor_reading = self._read_sensor()

        if sensor_reading is None:
            self._on_failed_cycle()
        else:
            self._on_successful_cycle()

        with self.sensor_lock:
            if sensor_reading is not None:
                self.sensor_stadistics['Current temperature'] = sensor_reading[1]
                self.sensor_stadistics['Current humidity'] = sensor_reading[2]
            self._publish_health()
            # Always signal, or the GUI label thread blocks for good.
            self.fast_sensor_ready.set()

    def _read_csv(self, path):
        try:
            with open(path, newline="") as f:
                reader = csv.reader(f)
                rows = list(reader)
        except FileNotFoundError:
            return list()

        # Drop malformed rows, otherwise a CSV truncated by a power cut
        # would raise on every later cycle and never recover.
        sensor_data = list()
        for row in rows:
            if len(row) != 3:
                continue
            try:
                np.datetime64(row[0])
                float(row[1])
                float(row[2])
            except ValueError:
                continue
            sensor_data.append(row)

        discarded = len(rows) - len(sensor_data)
        if discarded:
            self._log(f"discarded {discarded} malformed row(s) from {path}")
        return sensor_data

    def _save_data_to_csv(self, path, data):
        # Write to a temporary file and rename, so an interrupted write
        # cannot leave a half-written CSV behind.
        temp_path = path + ".tmp"
        with open(temp_path, 'w', newline="") as f:
            writer = csv.writer(f)
            writer.writerows(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)

    def _open_bus(self):
        self._close_bus()
        self._i2c = busio.I2C(board.SCL, board.SDA)
        # The SHT31D constructor issues a break + soft reset.
        self._sensor = adafruit_sht31d.SHT31D(self._i2c)

    def _close_bus(self):
        self._sensor = None
        if self._i2c is not None:
            try:
                self._i2c.deinit()
            except Exception:
                pass
            finally:
                self._i2c = None

    def _read_sensor(self):
        # Returns [timestamp, temperature, humidity], or None if the
        # sensor could not be read at all.
        for attempt in range(1, MAX_READ_ATTEMPTS + 1):
            try:
                if self._sensor is None:
                    self._open_bus()

                temperature = self._sensor.temperature
                # Each property access is a separate measurement, and
                # the sensor needs a breather between the two.
                time.sleep(MEASUREMENT_SPACING)
                humidity = self._sensor.relative_humidity

                if temperature is None or humidity is None:
                    raise RuntimeError("sensor returned no data")
                if not TEMPERATURE_RANGE[0] <= temperature <= TEMPERATURE_RANGE[1]:
                    raise ValueError(f"temperature out of range: {temperature}")
                if not HUMIDITY_RANGE[0] <= humidity <= HUMIDITY_RANGE[1]:
                    raise ValueError(f"humidity out of range: {humidity}")

                current_time = datetime.datetime.now().replace(microsecond=0).isoformat()
                return [current_time, round(temperature, 1), round(humidity, 1)]
            except (RuntimeError, ValueError, OSError) as e:
                # Only the cycle that starts an outage logs each attempt.
                if self._consecutive_failures == 0:
                    self._log(f"read attempt {attempt}/{MAX_READ_ATTEMPTS} failed: {e!r}")
                # Drop the bus so the next attempt rebuilds it from
                # scratch, soft-resetting the sensor on the way up.
                self._close_bus()
                if attempt < MAX_READ_ATTEMPTS:
                    time.sleep(RETRY_DELAY)
        return None

    def _on_successful_cycle(self):
        if self._consecutive_failures:
            self._log(f"sensor recovered after {self._consecutive_failures} failed cycle(s)")
        self._consecutive_failures = 0
        self._last_success = time.time()

    def _on_failed_cycle(self):
        self._consecutive_failures += 1
        failures = self._consecutive_failures
        if failures == 1 or failures % LOG_EVERY_N_FAILURES == 0:
            self._log(f"sensor unavailable ({failures} consecutive cycle(s))")
        self._escalate_recovery()

    def _escalate_recovery(self):
        # Rebuilding the bus already happened in _read_sensor. Anything
        # beyond that means the bus or the controller is stuck.
        failures = self._consecutive_failures
        try:
            if self._is_due(failures, DRIVER_REBIND_AFTER, DRIVER_REBIND_EVERY):
                self._log("rebinding the I2C kernel driver")
                self._close_bus()
                rebound = _i2c_recovery.driver_rebind()
                self._log(f"I2C driver {'rebound' if rebound else 'not rebound'}, "
                          f"sensor still unread")
            elif self._is_due(failures, BUS_CLEAR_AFTER, BUS_CLEAR_EVERY):
                self._log("clearing the I2C bus")
                self._close_bus()
                released = _i2c_recovery.bus_clear()
                self._log(f"bus clear {'released SDA' if released else 'left SDA low'}, "
                          f"sensor still unread")
        except Exception as e:
            # Recovery is best effort; never let it kill the worker.
            self._log(f"recovery step failed: {e!r}")

    @staticmethod
    def _is_due(failures, first_at, then_every):
        return failures == first_at or (failures > first_at and failures % then_every == 0)

    def _combine_and_filter_data(self, current_reading, previous_sensor_data):
        # Add the new reading at the top of a new list, leaving the
        # caller's list untouched. All values older than 7 days are
        # deleted.
        sensor_data = [current_reading, *previous_sensor_data]

        dates = np.array([entry[0] for entry in sensor_data], dtype='datetime64')
        last_7days = dates[dates > dates[0] - np.timedelta64(7, 'D')]

        return sensor_data[0:len(last_7days)]

    def _process_stadistics(self):
        # Generate useful data from the values.
        self.sensor_stadistics['Current temperature'] = self.sensor_variables['Temperature'][0]
        self.sensor_stadistics['Current humidity'] = self.sensor_variables['Humidity'][0]

        dates = np.array(self.sensor_variables['Timestamp'], dtype='datetime64')
        last_24h = dates[dates > dates[0] - np.timedelta64(1, 'D')]

        np_temperature = np.array(self.sensor_variables['Temperature'])
        self.sensor_stadistics['Max temperature'] = np.amax(np_temperature[0:len(last_24h)])
        self.sensor_stadistics['Min temperature'] = np.amin(np_temperature[0:len(last_24h)])

        np_humidity = np.array(self.sensor_variables['Humidity'])
        self.sensor_stadistics['Max humidity'] = np.amax(np_humidity[0:len(last_24h)])
        self.sensor_stadistics['Min humidity'] = np.amin(np_humidity[0:len(last_24h)])

    def _publish_health(self):
        # Lets the GUI tell a stale reading from a live one. Must be
        # called with sensor_lock held.
        self.sensor_stadistics['Sensor ok'] = self._consecutive_failures == 0
        self.sensor_stadistics['Last successful reading'] = self._last_success

    def _log(self, message):
        timestamp = datetime.datetime.now().strftime("%d/%m/%Y %H:%M:%S")
        print(f"{timestamp} - sensor_updater: {message}", file=sys.stderr, flush=True)
