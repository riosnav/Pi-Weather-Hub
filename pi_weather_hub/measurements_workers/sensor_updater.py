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

# MODULE_VARIABLES
CSV_PATH = "./measurements_workers/measurements_resources/local_measurements.csv"
FAST_UPDATE_PERIOD = 10
PLOT_UPDATE_PERIOD = 15*60


class SensorUpdater():
    """
    The SensorUpdater object is a multiprocessing oriented class which
    will periodically measure and store ambient temperature and relative
    humidity from a Adafruit SHT31-D sensor.

    ...

    Attributes
    ----------
    sensor_variables : multiprocessing.Manager().Dict()
        Formatted data fetched from the sensor.
    sensor_stadistics : multiprocessing.Manager().Dict()
        Various stadistic values (current, max. and min. temperature
        and humidity values in last 24 hours).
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

    def run(self):
        """Fetch and update data periodically."""
        last_plot_update = -1000
        while True:
            try:
                if time.time() > last_plot_update + PLOT_UPDATE_PERIOD:
                    last_plot_update = time.time()
                    previous_sensor_data = self._read_csv(CSV_PATH)
                    current_reading = self._read_sensor(previous_sensor_data)
                    sensor_data = self._combine_and_filter_data(
                        current_reading, previous_sensor_data)
                    self._save_data_to_csv(CSV_PATH, sensor_data)

                    np_sensor_data = np.array(sensor_data).T
                    with self.sensor_lock:
                        self.sensor_variables['Timestamp'] = np_sensor_data[0, :].tolist()
                        self.sensor_variables['Temperature'] = np_sensor_data[
                            1, :].astype(float).tolist()
                        self.sensor_variables['Humidity'] = np_sensor_data[
                            2, :].astype(float).tolist()
                        self._process_stadistics()
                        self.sensor_ready.set()
                else:
                    sensor_reading = self._read_sensor(previous_sensor_data)
                    with self.sensor_lock:
                        self.sensor_stadistics['Current temperature'] = sensor_reading[1]
                        self.sensor_stadistics['Current humidity'] = sensor_reading[2]
                        self.fast_sensor_ready.set()
            except Exception:
                # A worker that dies here stays dead until the Pi is
                # rebooted, so no failure may escape this loop.
                self._log("unhandled error in update cycle")
                traceback.print_exc(file=sys.stderr)
                sys.stderr.flush()
            time.sleep(FAST_UPDATE_PERIOD)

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

    def _log(self, message):
        timestamp = datetime.datetime.now().strftime("%d/%m/%Y %H:%M:%S")
        print(f"{timestamp} - sensor_updater: {message}", file=sys.stderr, flush=True)

    def _read_sensor(self, previous_sensor_data):
        try:
            i2c = busio.I2C(board.SCL, board.SDA)
            sensor = adafruit_sht31d.SHT31D(i2c)
            current_time = datetime.datetime.now().replace(microsecond=0).isoformat()
            current_temp = round(sensor.temperature, 1)
            current_hum = round(sensor.relative_humidity, 1)
            i2c.deinit()
            return [current_time, current_temp, current_hum]
        except (RuntimeError, ValueError, OSError) as e:
            print(datetime.datetime.now().strftime("%d/%m/%Y %H:%M:%S - "), end='', flush=True)
            print(e, file=sys.stderr, flush=True)
            current_time = datetime.datetime.now().replace(microsecond=0).isoformat()
            return [current_time, np.float64(previous_sensor_data[0][1]), np.float64(previous_sensor_data[0][2])]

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
