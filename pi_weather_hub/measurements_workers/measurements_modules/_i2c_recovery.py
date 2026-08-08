# _i2c_recovery.py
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
"""Helpers to revive a wedged I2C bus without rebooting the Pi.

Closing and reopening /dev/i2c-1 resets neither the BCM283x I2C
peripheral nor a slave stuck holding SDA low, so these two helpers
cover those cases.

They are a failsafe, not a fix for any fault seen so far: the long
standing "CRC mismatch" outages turned out to be the SHT31-D answering
correctly that it had no data yet (see MEASUREMENT_SPACING in
sensor_updater.py), with the bus and the controller both healthy
throughout. Expect these to stay dormant.
"""

# stdlib
import os
import subprocess
import time

# MODULE_VARIABLES
SDA_GPIO = 2
SCL_GPIO = 3
I2C_ALT_FUNCTION = "a0"                             # ALT0 = SDA1/SCL1 on BCM283x
I2C_DRIVER_PATH = "/sys/bus/platform/drivers/i2c-bcm2835"
I2C_DEVICE_NODE = "/dev/i2c-1"
CLOCK_HALF_PERIOD = 0.0001                          # I2C has no minimum clock rate
COMMAND_TIMEOUT = 10


def _pinctrl(*args):
    result = subprocess.run(["pinctrl", *args], check=True, capture_output=True,
                            text=True, timeout=COMMAND_TIMEOUT)
    return result.stdout


def _sda_is_released():
    # `pinctrl get 2` prints e.g. " 2: ip    pu | hi // GPIO2 = SDA1"
    output = _pinctrl("get", str(SDA_GPIO))
    try:
        return output.split("|")[1].strip().startswith("hi")
    except IndexError:
        return False


def bus_clear():
    """Free a slave that is holding SDA low.

    A slave interrupted mid-byte keeps driving SDA and corrupts every
    subsequent transfer. Taking the pins away from the I2C peripheral
    and clocking SCL up to nine times lets it finish shifting out its
    byte; a STOP condition then returns the bus to idle.

    Returns
    -------
    bool
        True if SDA was high (released) when the sequence finished.
    """
    _pinctrl("set", str(SCL_GPIO), "op", "dh")      # SCL: output, driven high
    _pinctrl("set", str(SDA_GPIO), "ip", "pu")      # SDA: input, so we can watch it
    try:
        for _ in range(9):
            if _sda_is_released():
                break
            _pinctrl("set", str(SCL_GPIO), "dl")
            time.sleep(CLOCK_HALF_PERIOD)
            _pinctrl("set", str(SCL_GPIO), "dh")
            time.sleep(CLOCK_HALF_PERIOD)

        # STOP condition: SDA rises while SCL is held high.
        _pinctrl("set", str(SDA_GPIO), "op", "dl")
        time.sleep(CLOCK_HALF_PERIOD)
        _pinctrl("set", str(SCL_GPIO), "dh")
        time.sleep(CLOCK_HALF_PERIOD)
        _pinctrl("set", str(SDA_GPIO), "dh")
        time.sleep(CLOCK_HALF_PERIOD)

        _pinctrl("set", str(SDA_GPIO), "ip", "pu")
        return _sda_is_released()
    finally:
        # Always hand the pins back to the I2C peripheral. No pull is
        # requested on purpose: GPIO2/3 come out of boot as "a0 --",
        # because the board carries its own 1.8k pull-ups, so bare a0
        # is the state these pins were borrowed in. Verified by reading
        # pinctrl after a clean boot on which bus_clear never ran.
        _pinctrl("set", str(SCL_GPIO), I2C_ALT_FUNCTION)
        _pinctrl("set", str(SDA_GPIO), I2C_ALT_FUNCTION)


def _platform_device():
    # The ARM I2C controller is the lowest-addressed device bound to the
    # driver (BSC1 at 0x_804000; BSC2 above it drives HDMI DDC).
    devices = sorted(name for name in os.listdir(I2C_DRIVER_PATH)
                     if name.endswith(".i2c"))
    if not devices:
        raise RuntimeError(f"no I2C platform device found in {I2C_DRIVER_PATH}")
    return devices[0]


def driver_rebind():
    """Unbind and rebind the kernel I2C driver.

    This reinitialises the controller itself, which is the part a reboot
    was previously needed for. Requires passwordless sudo.

    Returns
    -------
    bool
        True if the device node came back after the rebind.
    """
    device = _platform_device()
    for action in ("unbind", "bind"):
        subprocess.run(["sudo", "-n", "tee", os.path.join(I2C_DRIVER_PATH, action)],
                       input=device, check=True, capture_output=True,
                       text=True, timeout=COMMAND_TIMEOUT)
        time.sleep(0.5)

    for _ in range(20):
        if os.path.exists(I2C_DEVICE_NODE):
            return True
        time.sleep(0.25)
    return False
