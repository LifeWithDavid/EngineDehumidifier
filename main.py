import sys
import os
import time
import select
from machine import Pin, PWM, Timer, WDT, I2C
import onewire
import ds18x20
import dht
import ds3231

# Initialize the data pins (e.g., GP16, GP17)
# temp1_pin (GP16) communicates with the DS18B20 temp sensor on the heat exchanger
# dht_pin (GP17) communicates with the DHT22 temp/ humidiy sensor
temp1_pin = Pin(16)
dht_pin = machine.Pin(17)
led = Pin("LED", Pin.OUT)
maint_pin = Pin(10, Pin.IN, Pin.PULL_UP) #maintenance pin GP 10
valve_position = 0
log_period = 0
temp_set_point = 115 #set to 115
final_gel_temp = 80 #set to 80
target_humidity = 22 #set to 22    # humidity that initiates regeneration
regeneration_cycle = 1   # 1=normal dehumidify, 1=regenerate, 3=cooldown
cooldown_target = 30     # air temperature target to indicate that cooldown is complete set at 30
initial_regen_phase = 10 # number of hours where the gel temp is initially allowed to climb above final gel temp
heater_duty_cycle=1
current_heater_on = 1
current_heater_off = 1
heater_on_time = 1
heater_off_time = 1
#This configures the data logging
DATA_FILENAME = "data_log.csv"
regen_log_interval_ms = 1000 * 60 * 60 * 1 # 1 hour
normal_log_interval_ms = 1000 * 60 * 60 * 4  # 4 hours
test_over = 0   # a flag to terminate the trial
#setting up the RTC and control box temp sensor
i2c = I2C(1, sda=Pin(14), scl=Pin(15), freq=400000)  
print("I2C devices found:", [hex(addr) for addr in i2c.scan()])
rtc = ds3231.DS3231(i2c)
# Run this line ONCE to set the clock to today's date/time, then comment it out:
# rtc.datetime((2026, 11, 21, 7, 7, 18, 0, 0))
# initialize the dht driver
dht_sensor = dht.DHT22(dht_pin)
# Initialize the OneWire bus and the DS18B20 driver
ow = onewire.OneWire(temp1_pin)
ds_sensor = ds18x20.DS18X20(ow)

# Define specific sensor hex strings
HEATER_HEX = "28726129070000ad"
GEL_HEX    = "28d9ca290700004a"

# Convert the hex strings into the exact byte format MicroPython uses
heater_rom = bytes.fromhex(HEATER_HEX)
gel_rom    = bytes.fromhex(GEL_HEX)

print("Bus setup complete. Scanning network...")
roms = ds_sensor.scan()

# Verify that your specific sensors are physically present on the bus
has_heater = heater_rom in roms
has_gel    = gel_rom in roms

print(f"Heater Sensor Present: {has_heater}")
print(f"Gel Sensor Present: {has_gel}")

# Scan the bus for connected sensor addresses
print("Scanning for DS18B20 sensors...")
roms = ds_sensor.scan()
print(f"Found {len(roms)} sensor(s): {roms}")
print("-" * 45)

if not roms:
    print("No sensors found. Check your wiring and 4.7k resistor!")

# Set up input polling once, outside the main loop
poller = select.poll()
poller.register(sys.stdin, select.POLLIN)
# 5-Second Grace Period for Thonny connection (Before WDT starts!)

class ThreeWayValve:
    def __init__(self, servo_pin, ir_sensor_pin, sleep_func):
        self.servo = PWM(Pin(servo_pin))
        self.servo.freq(50)
        self.sensor = Pin(ir_sensor_pin, Pin.IN, Pin.PULL_UP)
        # Store the passed-in function as an attribute of this object
        self.sleep = sleep_func
        self.is_verified = False

    def move_to_regen(self):
        self.is_verified = False
        self.servo.duty_ns(2400000)
        self.sleep(2, 2)  
        self.servo.duty_ns(0)  # De-energize SG92R motor
        
        # Update the saved attribute AND return the result
        self.is_verified = (self.sensor.value() == 0) # sensor is 0 when valve is in regen
        print(self.sensor.value())
        return self.is_verified

    def move_to_normal(self):
        self.is_verified = False
        self.servo.duty_ns(500000)
        self.sleep(2, 2)  
        self.servo.duty_ns(0)  # De-energize SG92R motor
        
        # Update the saved attribute AND return the result
        self.is_verified = (self.sensor.value() == 1)
        print(self.sensor.value())
        return self.is_verified
    
    def de_energize(self): # turn off pulses to servo
        self.servo.duty_ns(0)  # De-energize SG92R motor

class AirPump:
    def __init__(self, pump_pin):
        self.pump = Pin(pump_pin, Pin.OUT)
        self.pump.off()  # Safe default state on startup
        
    def turn_on(self):
        self.pump.on()

    def turn_off(self):
        self.pump.off()
        
    def is_running(self):
        return self.pump.value()
    
class Heater:
    def __init__(self, heater_pin, temp_set_point):
        self.pin = Pin(heater_pin, Pin.OUT)
        self.temp_set_point = temp_set_point
        self.pin.off #safe default state on startup
        
    #  Internal State & Duty-Cycle Tracking
        self.is_on = False
        self.window_start_ms = time.ticks_ms()
        self.on_time_ms = 0
        self.update_window_ms = 0
        self.last_check_ms = time.ticks_ms()
        self.duty_cycle = 0.0
        self.previous_state = 0
        self.is_on = False
  
    def turn_off(self):
        #Force heater off safely (used in cooldown, drying, or faults).
        self.pin.off()
        self.is_on = False
        self._update_duty_tracking()
        
    def regulate(self, current_temp):
        if current_temp < self.temp_set_point:
            self.pin.on()
            self.is_on = True
        elif current_temp >= self.temp_set_point:
            self.pin.off()
            self.is_on = False
        self._update_duty_tracking()
            
    def _update_duty_tracking(self):
        #Internal helper method to calculate heater duty cycle %.
        now = time.ticks_ms()
        elapsed = time.ticks_diff(now, self.last_check_ms)
        self.update_window_ms += elapsed
        if self.is_on:  # Is the heater on?
            self.on_time_ms += elapsed
            if self.previous_state == 0: # Was the heater off last time?
                self.duty_cycle = (100 * (self.on_time_ms/self.update_window_ms))
                self.on_time_ms = 0  # reset the on time
                self.update_window_ms = 0 #reset the update window time
            self.previous_state = 1 #Update the previous state to "on"    
        else:  #the heater is off
            self.previous_state = 0 # the heater is off so update the previous state
        self.last_check_ms = now 

# --- Data Logging to Flash RAM Function ---
def log_data(sensor_value_1, sensor_value_2, sensor_value_3, sensor_value_4, sensor_value_5, pin_state_1, pin_state_2, calc_value_1, state_1):
#   Appends data and system configuration straight to Pico Flash RAM
    # Create the daily timestamp string
    t = rtc.datetime()
    rtc_timestamp = f"{(t[0]-2000):02d}-{t[1]:02d}-{t[2]:02d} {t[4]:02d}:{t[5]:02d}"

    # Format the data row
    log_entry = (
        f"{rtc_timestamp},{sensor_value_1:.1f},{sensor_value_2:.1f},{sensor_value_3:.1f},{sensor_value_4:.1f},"
        f"{sensor_value_5:.1f},{pin_state_1},{pin_state_2},{calc_value_1:.0f},{state_1:.0f} \n"
    )
    try:
    # Open in append mode ('a'). This automatically creates the file if missing.
        with open(DATA_FILENAME, "a") as f:
            f.write(log_entry)
        print(f"Logged: {log_entry.strip()}")
    except Exception as e:
        print(f"Flash Write Error: {e}")
        
def read_sensors():
 # DS18B20 read and report loop  
    # Start temperature conversion across all connected sensors
    ds_sensor.convert_temp() 
    # The sensor requires at least 750ms to process the conversion
    time.sleep_ms(750)
    # Read the heater sensor if it is connected
    if has_heater:
        heater_temp = ds_sensor.read_temp(heater_rom)
    else:
        print("Heater Temp: OFFLINE", end=" | ")
    # Read the gel sensor if it is connected
    if has_gel:
        gel_temp = ds_sensor.read_temp(gel_rom)
    else:
        print("Gel Temp: OFFLINE")
    # DHT22 read and report
    dht_sensor.measure()
    air_temp = dht_sensor.temperature()
    humidity_percent = dht_sensor.humidity()
    ambient_temp = rtc.temperature()
    # convert uptime to seconds
    uptime_seconds = time.ticks_ms() / 1000.0
    return heater_temp, gel_temp, air_temp, humidity_percent, ambient_temp, uptime_seconds

def watchdog_sleep(sleep_time, blink_number):
    # This feeds the watchdog time while sleeping and blinking a status led
    # There can be up to 5 blinks before the watchdog gets starved (maybe 6)
    sleep_time_start = time.ticks_ms() / 1000.0
    blink_target = blink_number
    while (time.ticks_ms() / 1000.0) - sleep_time_start < sleep_time:
        wdt.feed()
        while blink_number >= 1:
            led.value(1)  # Turn LED on
            time.sleep(0.5)
            led.value(0)  # Turn LED off
            time.sleep(0.5)
            blink_number = blink_number - 1
            wdt.feed()
        time.sleep(1)
        blink_number = blink_target

def safety_shutdown():
    print("System halted for safety. Activating trap loop.")
    valve.de_energize()
    heater.turn_off()
    purge_pump.turn_off()
    regen_pump.turn_off()
    regeneration_cycle = 5
    # trigger_safety_shutdown()
    while regeneration_cycle == 5:
        log_data(heater_temp, gel_temp, air_temp, ambient_temp, humidity_percent, valve_position, heater.pin.value(
            ), heater_duty_cycle, regeneration_cycle)
        watchdog_sleep(21600, 5) # log every 6 hours
        
# Instantionate variables        
valve = ThreeWayValve(servo_pin=18, ir_sensor_pin=20, sleep_func=watchdog_sleep)            
# Create two separate objects from the same blueprint
purge_pump = AirPump(4)
regen_pump = AirPump(6)
heater = Heater(2, temp_set_point)

if maint_pin.value() == 0:
    print("--- MAINTENANCE MODE ACTIVE ---")
    print("Watchdog disabled. Safe to download logs or edit main.py.")
    sys.exit()
print("Booting... Press Stop in Thonny within 5 seconds to access files.")
time.sleep(5)
# Now start the Watchdog Timer for unattended operation
wdt = WDT(timeout=8000)
            
# ****************Main Loop ***************************************
print("--- Flash Logging System Online ---")
# Check if file exists; if not, write a CSV header row
try:
    os.stat(DATA_FILENAME)
except OSError:
    with open(DATA_FILENAME, "w") as f:
        f.write("Timestamp,Heat Ext Temp, Gel Temp, Air Temp, Ambient Temp, Air Humidity, Valve Position, Heater State, Heater Duty Cycle, Regen Cycle \n")        
if valve.move_to_regen():
    print("Valve verified in regen position")   #set the valve to to purge to see if the humidity is low enough
purge_pump.turn_on()
regen_pump.turn_off()
with open(DATA_FILENAME, "a") as f:
    f.write("REBOOTING \n") #log that the program had to reboot
print(f"Purge: {purge_pump.is_running()} | Regen: {regen_pump.is_running()}")
watchdog_sleep(20,4) # wait while purge gets established
if valve.move_to_normal():
    print("Valve verified in normal position")   
last_log_time = time.ticks_add(time.ticks_ms(), -normal_log_interval_ms)
# Control loop (DS18B20 read, DHT22 read, servo control, heater control
#while roms:
while True:
    try:
        heater_temp, gel_temp, air_temp, humidity_percent, ambient_temp, uptime_seconds = read_sensors()
        print(f"[{uptime_seconds:.0f}s]: Heater Temp: {heater_temp:.2f}°C | Gel Temp: {gel_temp:.2f}°C", end=" ")
        print("Air Temp.: {:.2f} °C".format(air_temp),end=" ")
        print(" Humid.: {:.2f} %".format(humidity_percent), end=" ")
        print(" Normal")
        print("-" * 40)  # prints separator line      
        watchdog_sleep(4, 1) # Wait 4 seconds before the next readings
        current_time = time.ticks_ms()
        if time.ticks_diff(current_time, last_log_time) >= normal_log_interval_ms: #enters log every hour (3600000 ms)
            log_data(heater_temp, gel_temp, air_temp, ambient_temp, humidity_percent, valve_position, heater.pin.value(
                ), heater_duty_cycle, regeneration_cycle)
            last_log_time = current_time
        if humidity_percent > target_humidity:
            regeneration_cycle = 2
            regen_pump.turn_on()
            print ("\n [ALERT] Entering regeneration cycle")
            regen_start_time = time.ticks_ms()
            
            log_period = 0   #start the loop for logging during regenration
            if valve.move_to_regen():
                #set valve to vent position
                print("Initializing 115°C silica gel regeneration cycle...")
                # start_heater_loop()
            else:
                print("Failed to initiate regeneration cycle; safety shutdown initiated")
                safety_shutdown()
            last_log_time = time.ticks_add(time.ticks_ms(), -regen_log_interval_ms)
            while regeneration_cycle == 2:
                current_time = time.ticks_ms()
                if time.ticks_diff(current_time, last_log_time) >= regen_log_interval_ms: #enters log every hour (3600000 ms)
                    log_data(heater_temp, gel_temp, air_temp, ambient_temp, humidity_percent, valve_position, heater.pin.value(
                        ), heater_duty_cycle, regeneration_cycle)
                    last_log_time = current_time
                watchdog_sleep(4, 2)
# control for heater
                heater_temp, gel_temp, air_temp, humidity_percent, ambient_temp, uptime_seconds = read_sensors()
                heater.regulate(heater_temp)
                heater_duty_cycle = heater.duty_cycle
                heater_temp, gel_temp, air_temp, humidity_percent, ambient_temp, uptime_seconds = read_sensors()
                current_heater_off = uptime_seconds
                print(f"[{uptime_seconds:.0f}s]: Heater Temp: {heater_temp:.2f}°C | Gel Temp: {gel_temp:.2f}°C", end=" ")
                print("Air Temp.: {:.2f} °C".format(air_temp),end=" ")
                print(" Humid.: {:.2f} %".format(humidity_percent), end=" ")
                print(" Htr. D.C.: {:.0f} %".format(heater_duty_cycle))
                print("-" * 40)  # prints separator line

                current_regen_time = time.ticks_ms()
                if time.ticks_diff(current_regen_time, regen_start_time) > (1000 *60 * 60 * initial_regen_phase):# ignore gel temp for first 4 hours
                    if gel_temp > final_gel_temp:  #begin cooldown
                        regeneration_cycle = 3
                        heater_duty_cycle = 0
                    
                if regeneration_cycle == 3:
                    print("\n[ALERT] entering cooldown phase!")
#                    de_energize()
                    heater.turn_off()
                    last_log_time = time.ticks_add(time.ticks_ms(), -regen_log_interval_ms)
                    while regeneration_cycle == 3:
                        heater_temp, gel_temp, air_temp, humidity_percent, ambient_temp, uptime_seconds = read_sensors()
                        current_time = time.ticks_ms()
                        if time.ticks_diff(current_time, last_log_time) >= regen_log_interval_ms: #enters log every hour (3600000 ms)
                            log_data(heater_temp, gel_temp, air_temp, ambient_temp, humidity_percent, valve_position, heater.pin.value(
                                ), heater_duty_cycle, regeneration_cycle)
                            last_log_time = current_time
                        watchdog_sleep(4, 3)                       
                        if air_temp < cooldown_target:
                            if valve.move_to_normal():
                                print("Regeneration over; resuming normal operation")
                            else:
                                print("Regeneration over; system not in normal configuration")
                                print("Initiating shutdown")
                                safety_shutdown()
                            watchdog_sleep(2, 1)
                            valve_position = 0
                            regeneration_cycle = 1
                            regen_pump.turn_off()
                            log_data(heater_temp, gel_temp, air_temp, ambient_temp, humidity_percent, valve_position, heater.pin.value(
                                ), heater_duty_cycle, regeneration_cycle)
#                             break
                        print(f"[{uptime_seconds:.0f}s]: Heater Temp: {heater_temp:.2f}°C | Gel Temp: {gel_temp:.2f}°C", end=" ")
                        print("Air Temp.: {:.2f} °C".format(air_temp),end=" ")
                        print(" Humid.: {:.2f} %".format(humidity_percent), end=" ")
                        print(" Cooldown")
                        print("-" * 40)  # prints separator line
                        watchdog_sleep(240, 3)              
        
    except KeyboardInterrupt:
        valve.de_energize()
        heater.turn_off()
        purge_pump.turn_off()
        regen_pump.turn_off()
        log_data(heater_temp, gel_temp, air_temp, ambient_temp, humidity_percent, valve_position, heater.pin.value(
            ), heater_duty_cycle, regeneration_cycle)
        print("\nMonitoring stopped, heater off, timer off, data logged.")
        break

