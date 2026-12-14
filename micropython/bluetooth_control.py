from machine import Pin, PWM
import bluetooth
import struct
import time
import urandom

# Konfigurace PWM
FREQ = 1000

# Konfigurace hvězd: (Červená GPIO, Zelená GPIO)
center = (
    PWM(Pin(4), freq=FREQ),
    PWM(Pin(5), freq=FREQ),
)

middle = (
    PWM(Pin(2), freq=FREQ),
    PWM(Pin(3), freq=FREQ),
)

outer = (
    PWM(Pin(0), freq=FREQ),
    PWM(Pin(1), freq=FREQ),
)

stars = [center, middle, outer]

# Tlačítko na GPIO6 (aktivní v 0 -> sepnutím proti GND)
BUTTON_PIN = 6
DEBOUNCE_MS = 200
button = Pin(BUTTON_PIN, Pin.IN, Pin.PULL_UP)

_last_press_ms = 0
_next_effect_requested = False

# Stav hvězdy řízený přes BLE ('ON' = zapnuto, 'OFF' = vypnuto)
star_enabled = True

MAX_BRIGHTNESS = 100
GAMMA = 2.2

# --- BLE Nordic UART Service (NUS) ---
_IRQ_CENTRAL_CONNECT = 1
_IRQ_CENTRAL_DISCONNECT = 2
_IRQ_GATTS_WRITE = 3

_NUS_UUID_HEX = "6E400001B5A3F393E0A9E50E24DCCA9E"
_NUS_UUID = bluetooth.UUID("6E400001-B5A3-F393-E0A9-E50E24DCCA9E")
_RX_UUID = bluetooth.UUID("6E400002-B5A3-F393-E0A9-E50E24DCCA9E")  # Mobil -> ESP32
_TX_UUID = bluetooth.UUID("6E400003-B5A3-F393-E0A9-E50E24DCCA9E")  # ESP32 -> Mobil

_UART_SERVICE = (
    _NUS_UUID,
    (
        (_TX_UUID, bluetooth.FLAG_NOTIFY),
        (_RX_UUID, bluetooth.FLAG_WRITE | bluetooth.FLAG_WRITE_NO_RESPONSE),
    ),
)

_ADV_FLAG_GENERAL_DISCOVERABLE = 0x02
_ADV_FLAG_BR_EDR_NOT_SUPPORTED = 0x04
_ADV_TYPE_FLAGS = 0x01
_ADV_TYPE_NAME = 0x09
_ADV_TYPE_UUID128_COMPLETE = 0x07


def _adv_payload(name="Star-C3"):
    payload = bytearray()
    payload.extend(struct.pack("BB", 2, _ADV_TYPE_FLAGS))
    payload.append(_ADV_FLAG_GENERAL_DISCOVERABLE | _ADV_FLAG_BR_EDR_NOT_SUPPORTED)

    name_bytes = name.encode("utf-8")
    payload.extend(struct.pack("BB", len(name_bytes) + 1, _ADV_TYPE_NAME))
    payload.extend(name_bytes)

    # 128bitové UUID v little-endian pořadí
    uuid_bytes = bytes(reversed(bytes.fromhex(_NUS_UUID_HEX)))
    payload.extend(struct.pack("BB", len(uuid_bytes) + 1, _ADV_TYPE_UUID128_COMPLETE))
    payload.extend(uuid_bytes)
    return payload


class BleSerialStar:
    def __init__(self, name="Star-C3", on_command=None):
        self._name = name
        print("[BLE] Inicializace BLE...")
        self._ble = bluetooth.BLE()
        self._ble.active(True)
        self._ble.irq(self._irq)
        self._on_command = on_command
        self._conn_handles = set()
        self._payload = _adv_payload(name)

        ((self._tx_handle, self._rx_handle),) = self._ble.gatts_register_services((_UART_SERVICE,))
        print("[BLE] Služba Nordic UART zaregistrována.")
        self._advertise()

    def _advertise(self, interval_us=250000):
        self._ble.gap_advertise(None)
        self._ble.gap_advertise(interval_us, adv_data=self._payload)
        print("[BLE] Vysílám reklamu jako '{}'".format(self._name))

    def send(self, text):
        data = text.encode("utf-8")
        for conn_handle in self._conn_handles:
            try:
                self._ble.gatts_notify(conn_handle, self._tx_handle, data)
            except OSError as exc:
                print("[BLE] Chyba odeslání notifikace:", exc)

    def _irq(self, event, data):
        if event == _IRQ_CENTRAL_CONNECT:
            conn_handle, addr_type, addr = data
            self._conn_handles.add(conn_handle)
            mac = ":".join("{:02x}".format(b) for b in addr)
            print("[BLE] Mobil připojen | handle={} | MAC={}".format(conn_handle, mac))
            self.send("CONNECTED: send ON or OFF\n")
        elif event == _IRQ_CENTRAL_DISCONNECT:
            conn_handle, addr_type, addr = data
            self._conn_handles.discard(conn_handle)
            print("[BLE] Mobil odpojen | handle={}".format(conn_handle))
            self._advertise()
        elif event == _IRQ_GATTS_WRITE:
            conn_handle, attr_handle = data
            if attr_handle == self._rx_handle:
                raw = self._ble.gatts_read(self._rx_handle)
                if raw and self._on_command:
                    decoded = raw.decode("utf-8", "ignore")
                    print("[BLE] Přijato z mobilu:", repr(decoded))
                    self._on_command(decoded)


def _gamma_duty(percent):
    if percent <= 0:
        return 0
    clamped = min(percent, MAX_BRIGHTNESS) / 100.0
    corrected = clamped ** GAMMA
    return int(corrected * 65535)


def set_star(star, red, green):
    if not star_enabled:
        red = 0
        green = 0
    star[0].duty_u16(_gamma_duty(red))
    star[1].duty_u16(_gamma_duty(green))


def set_all(red, green):
    for star in stars:
        set_star(star, red, green)


def all_off():
    for star in stars:
        star[0].duty_u16(0)
        star[1].duty_u16(0)


def _button_handler(pin):
    global _last_press_ms, _next_effect_requested
    now = time.ticks_ms()
    if time.ticks_diff(now, _last_press_ms) > DEBOUNCE_MS:
        _last_press_ms = now
        _next_effect_requested = True
        print("[BTN] Stisknuto tlačítko na GPIO6 -> další efekt")


button.irq(trigger=Pin.IRQ_FALLING, handler=_button_handler)


def effect_aborted():
    return (not star_enabled) or _next_effect_requested


def wait_ms(duration_ms):
    deadline = time.ticks_add(time.ticks_ms(), duration_ms)
    while time.ticks_diff(deadline, time.ticks_ms()) > 0:
        if effect_aborted():
            return False
        time.sleep_ms(10)
    return True


def fade_star(star, target_red, target_green, start_red=0, start_green=0, duration_ms=350, steps=30):
    delay_ms = max(1, duration_ms // steps)
    for i in range(steps + 1):
        if effect_aborted():
            return False
        t = i / steps
        r = start_red + (target_red - start_red) * t
        g = start_green + (target_green - start_green) * t
        set_star(star, r, g)
        if not wait_ms(delay_ms):
            return False
    return True


def effect_golden_wave(cycles=2):
    for _ in range(cycles):
        if effect_aborted():
            return
        all_off()

        for star in stars:
            if not fade_star(star, 100, 45, 0, 0, duration_ms=320, steps=25):
                return
            if not wait_ms(80):
                return

        if not wait_ms(200):
            return

        for star in reversed(stars):
            if not fade_star(star, 0, 100, 100, 45, duration_ms=320, steps=25):
                return
            if not wait_ms(80):
                return

        if not wait_ms(250):
            return


def effect_alternating_rings(steps=12, interval_ms=260):
    palette = [
        (100, 0),
        (0, 100),
        (100, 55),
    ]
    for s in range(steps):
        if effect_aborted():
            return
        for idx, star in enumerate(stars):
            r, g = palette[(idx + s) % len(palette)]
            set_star(star, r, g)
        if not wait_ms(interval_ms):
            return


def effect_breathing_heart(cycles=3, duration_ms=1800):
    half = duration_ms // 2
    steps = 45
    delay_ms = max(1, half // steps)

    for _ in range(cycles):
        for i in range(steps + 1):
            if effect_aborted():
                return
            level = (i / steps) * 100
            set_all(level, level * 0.75)
            if not wait_ms(delay_ms):
                return

        for i in range(steps, -1, -1):
            if effect_aborted():
                return
            level = (i / steps) * 100
            set_all(level, level * 0.75)
            if not wait_ms(delay_ms):
                return

        if not wait_ms(150):
            return


def effect_sparkle(flashes=35, min_delay_ms=45, max_delay_ms=160):
    colors = [
        (100, 0),
        (0, 100),
        (100, 80),
        (100, 35),
        (0, 0),
    ]
    for _ in range(flashes):
        if effect_aborted():
            return
        star = stars[urandom.getrandbits(4) % len(stars)]
        r, g = colors[urandom.getrandbits(4) % len(colors)]
        set_star(star, r, g)
        span = max_delay_ms - min_delay_ms
        delay = min_delay_ms + (urandom.getrandbits(8) % (span + 1))
        if not wait_ms(delay):
            return

    all_off()
    wait_ms(200)


ble = None
_rx_buffer = ""


def _process_token(token):
    global star_enabled
    cmd = token.strip().upper()
    if not cmd:
        return

    if cmd == "ON":
        star_enabled = True
        print("[STAR] Zapnuto přes BLE (příkaz 'ON')")
        if ble:
            ble.send("STAR: ON\n")
    elif cmd == "OFF":
        star_enabled = False
        all_off()
        print("[STAR] Vypnuto přes BLE (příkaz 'OFF')")
        if ble:
            ble.send("STAR: OFF\n")
    else:
        print("[BLE] Neznámý příkaz:", repr(cmd))


def handle_ble_command(text):
    global _rx_buffer
    _rx_buffer += text

    # Pokud zpráva obsahuje konec řádku, zpracujeme všechny celé řádky
    if "\n" in _rx_buffer or "\r" in _rx_buffer:
        normalized = _rx_buffer.replace("\r", "\n")
        parts = normalized.split("\n")
        _rx_buffer = parts[-1]
        for line in parts[:-1]:
            _process_token(line)

    # Podpora pro aplikace, které posílají 'ON' nebo 'OFF' bez znaku nového řádku
    stripped = _rx_buffer.strip().upper()
    if stripped in ("ON", "OFF"):
        _rx_buffer = ""
        _process_token(stripped)


def run_show():
    global ble, _next_effect_requested
    print("[SYS] Start programu hvězdy na ESP32-C3")
    ble = BleSerialStar(name="Star-C3", on_command=handle_ble_command)

    effects = [
        effect_golden_wave,
        effect_alternating_rings,
        effect_breathing_heart,
        effect_sparkle,
    ]
    index = 0
    was_disabled = False

    while True:
        if not star_enabled:
            if not was_disabled:
                print("[STAR] Hvězda je v klidovém režimu (OFF)")
                was_disabled = True
            all_off()
            time.sleep_ms(50)
            continue

        if was_disabled:
            print("[STAR] Obnovuji efekty (ON)")
            was_disabled = False

        _next_effect_requested = False
        print("[EFF] Spouštím efekt {} ({})".format(index + 1, effects[index].__name__))
        effects[index]()

        if star_enabled:
            index = (index + 1) % len(effects)


if __name__ == "__main__":
    run_show()