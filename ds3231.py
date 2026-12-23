# Minimal, reliable DS3231 RTC driver for MicroPython
class DS3231:
    def __init__(self, i2c, addr=0x68):
        self.i2c = i2c
        self.addr = addr

    def _bcd2dec(self, bcd):
        return (bcd // 16) * 10 + (bcd % 16)

    def _dec2bcd(self, dec):
        return (dec // 10) * 16 + (dec % 10)

    def datetime(self, dt=None):
        if dt is None:
            # Read 7 time registers starting at 0x00
            data = self.i2c.readfrom_mem(self.addr, 0x00, 7)
            sec = self._bcd2dec(data[0] & 0x7F)
            minute = self._bcd2dec(data[1] & 0x7F)
            hour = self._bcd2dec(data[2] & 0x3F)
            weekday = self._bcd2dec(data[3] & 0x07)
            day = self._bcd2dec(data[4] & 0x3F)
            month = self._bcd2dec(data[5] & 0x1F)
            year = self._bcd2dec(data[6]) + 2000
            return (year, month, day, weekday, hour, minute, sec, 0)
        else:
            # Write tuple: (year, month, day, weekday, hour, minute, second, subsecond)
            buf = bytearray(7)
            buf[0] = self._dec2bcd(dt[6])         # Seconds
            buf[1] = self._dec2bcd(dt[5])         # Minutes
            buf[2] = self._dec2bcd(dt[4])         # Hours (24h mode)
            buf[3] = self._dec2bcd(dt[3])         # Weekday (1-7)
            buf[4] = self._dec2bcd(dt[2])         # Day
            buf[5] = self._dec2bcd(dt[1])         # Month
            buf[6] = self._dec2bcd(dt[0] - 2000)  # Year
            self.i2c.writeto_mem(self.addr, 0x00, buf)
    def temperature(self):
        # Read 2 bytes starting at temperature register 0x11
        data = self.i2c.readfrom_mem(self.addr, 0x11, 2)
        # data[0] is the signed integer part; upper 2 bits of data[1] are 0.25C fractions
        msb = data[0]
        lsb = data[1]
        if msb & 0x80:  # Handle negative temperatures (two's complement)
            msb -= 256
        return msb + ((lsb >> 6) * 0.25)
