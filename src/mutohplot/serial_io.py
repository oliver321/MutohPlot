import re
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic, sleep


@dataclass(frozen=True, slots=True)
class BufferProfile:
    name: str
    chunk_size: int
    inter_chunk_delay_s: float
    hpgl_command_chars: int


BUFFER_PROFILES = {
    "large": BufferProfile("large", 16384, 0.0, 16384),
    "small": BufferProfile("small", 512, 0.02, 800),
}

XON = 0x11
XOFF = 0x13
FLOW_CONTROL_POLL_S = 0.05


@dataclass(frozen=True, slots=True)
class SerialSettings:
    port: str
    baudrate: int = 19200
    bytesize: int = 8
    parity: str = "N"
    stopbits: float = 1
    xonxoff: bool = True
    rtscts: bool = False
    dsrdtr: bool = False
    timeout_s: float = 30.0
    write_timeout_s: float | None = None


class SerialTransmissionError(RuntimeError):
    """A serial transmission failed after the port was opened."""


class SerialTransmissionCancelled(RuntimeError):
    """A serial transmission was cancelled by the operator."""


def require_pyserial():
    try:
        import serial
        from serial.tools import list_ports
    except ImportError as error:
        raise RuntimeError("Serial support requires pyserial: pip install pyserial") from error
    return serial, list_ports


def list_serial_ports():
    _, list_ports = require_pyserial()
    return [
        {"device": port.device, "description": port.description or "", "hwid": port.hwid or ""}
        for port in list_ports.comports()
    ]


def open_serial(settings):
    serial, _ = require_pyserial()
    parity = {
        "N": serial.PARITY_NONE,
        "E": serial.PARITY_EVEN,
        "O": serial.PARITY_ODD,
    }[settings.parity.upper()]
    return serial.Serial(
        port=settings.port,
        baudrate=settings.baudrate,
        bytesize=settings.bytesize,
        parity=parity,
        stopbits=settings.stopbits,
        timeout=settings.timeout_s,
        write_timeout=settings.write_timeout_s,
        # PL2303 adapters can retain a stopped 256-byte transmit buffer when
        # kernel IXON is enabled. MutohPlot handles XON/XOFF in userspace so
        # long plotter pauses remain supported without relying on that state.
        xonxoff=False,
        rtscts=settings.rtscts,
        dsrdtr=settings.dsrdtr,
    )


def serial_status(settings):
    connection = open_serial(settings)
    try:
        return {
            "port": connection.port,
            "baudrate": connection.baudrate,
            "xonxoff": settings.xonxoff,
            "xonxoff_mode": "userspace" if settings.xonxoff else "disabled",
            "rtscts": connection.rtscts,
            "dsrdtr": connection.dsrdtr,
            "cts": bool(connection.cts),
            "dsr": bool(connection.dsr),
            "cd": bool(connection.cd),
            "ri": bool(connection.ri),
        }
    finally:
        connection.close()


def _read_plotter_response(
    connection, timeout_s: float, command: str, *, require_terminator: bool = False
) -> str:
    deadline = monotonic() + timeout_s
    data = bytearray()
    while monotonic() < deadline:
        chunk = connection.read(connection.in_waiting or 1)
        if chunk:
            data.extend(chunk)
            if b"\r" in data or b"\n" in data:
                break
    if not data or (require_terminator and b"\r" not in data and b"\n" not in data):
        raise SerialTransmissionError(f"Der Plotter hat nicht auf {command} geantwortet")
    try:
        return bytes(data).decode("ascii").strip()
    except UnicodeDecodeError as error:
        raise SerialTransmissionError("Der Plotter hat eine ungültige Antwort gesendet") from error


def _buffer_empty(connection, timeout_s: float) -> bool:
    connection.write(b"\x1b.O")
    response = _read_plotter_response(connection, timeout_s, "ESC.O", require_terminator=True)
    response = response.replace(chr(XON), "").replace(chr(XOFF), "").strip()
    if not re.fullmatch(r"[0-9]{1,5}", response) or int(response) > 65535:
        raise SerialTransmissionError("Ungültige Plotterstatus-Antwort")
    # HP-GL extended status bit 3 indicates an empty input buffer.
    return bool(int(response) & 8)


def plotter_buffer_empty(settings, connection_factory=None) -> bool:
    connection = (connection_factory or open_serial)(
        replace(settings, timeout_s=0.1, write_timeout_s=0.5)
    )
    try:
        return _buffer_empty(connection, 0.4)
    finally:
        connection.close()


def abort_plotter(settings, connection_factory=None) -> bool:
    connection = (connection_factory or open_serial)(
        replace(settings, timeout_s=0.1, write_timeout_s=0.5)
    )
    try:
        connection.write(b"\x1b.K")
        for _ in range(5):
            if _buffer_empty(connection, 0.4):
                return True
            sleep(0.2)
        return False
    finally:
        connection.close()


def query_hard_clip(settings, timeout_s: float = 5.0, connection_factory=None) -> dict:
    """Read output factors and current hard-clip limits without moving the plotter."""
    connection = (connection_factory or open_serial)(settings)
    try:
        connection.reset_input_buffer()
        connection.write(b"OF;")
        connection.flush()
        factors = _read_plotter_response(connection, timeout_s, "OF;")
        connection.reset_input_buffer()
        connection.write(b"OH;")
        connection.flush()
        limits = _read_plotter_response(connection, timeout_s, "OH;")
        try:
            factor_x, factor_y = [float(value) for value in re.split(r"\s*,\s*", factors)]
            x_min, y_min, x_max, y_max = [float(value) for value in re.split(r"\s*,\s*", limits)]
        except (TypeError, ValueError) as error:
            raise SerialTransmissionError(
                f"Unerwartete Plotterantwort: OF={factors!r}, OH={limits!r}"
            ) from error
        if factor_x <= 0 or factor_y <= 0 or x_max <= x_min or y_max <= y_min:
            raise SerialTransmissionError(
                f"Ungültige Plottergrenzen: OF={factors!r}, OH={limits!r}"
            )
        return {
            # XP-500 axis 1 follows media feed (length); axis 2 is paper width.
            "width_mm": round((y_max - y_min) / factor_y, 2),
            "height_mm": round((x_max - x_min) / factor_x, 2),
            "factor_x": factor_x,
            "factor_y": factor_y,
            "limits": [x_min, y_min, x_max, y_max],
        }
    except SerialTransmissionError as error:
        raise SerialTransmissionError(f"Plotterabfrage auf {settings.port}: {error}") from error
    except (OSError, TimeoutError) as error:
        raise SerialTransmissionError(
            f"Plotterabfrage auf {settings.port} fehlgeschlagen: {error}"
        ) from error
    finally:
        connection.close()


def prepare_transmission(connection, settings):
    """Start a new userspace XON/XOFF transmission with clean input.

    The driver is opened without kernel IXON, so stale PL2303/TTY stop state does
    not survive a process restart. MutohPlot still honors XOFF and XON itself.
    """
    try:
        connection.reset_input_buffer()
    except (AttributeError, OSError) as error:
        raise SerialTransmissionError(
            f"Could not reset XON/XOFF state on {settings.port}: {error}"
        ) from error


def read_flow_control(connection, paused: bool) -> bool:
    waiting = connection.in_waiting
    if not waiting:
        return paused
    for value in connection.read(waiting):
        if value == XOFF:
            paused = True
        elif value == XON:
            paused = False
    return paused


def wait_until_resumed(
    connection,
    paused: bool,
    timeout_s: float | None = None,
    port: str = "serial port",
    sleeper=sleep,
    clock=monotonic,
    control=None,
    flow_control=None,
) -> bool:
    paused = read_flow_control(connection, paused)
    pause_started = clock() if paused else None
    if paused and flow_control:
        flow_control(True)
    while paused:
        if control:
            control()
        if timeout_s is not None and clock() - pause_started >= timeout_s:
            raise SerialTransmissionError(
                f"XOFF pause on {port} exceeded write timeout of {timeout_s:g} seconds"
            )
        sleeper(FLOW_CONTROL_POLL_S)
        paused = read_flow_control(connection, paused)
    if pause_started is not None and flow_control:
        flow_control(False)
    return paused


def send_bytes(
    data,
    settings,
    profile,
    progress=None,
    connection_factory=None,
    sleeper=sleep,
    control=None,
    flow_control=None,
):
    connection = (connection_factory or open_serial)(settings)
    sent = 0
    paused = False
    try:
        prepare_transmission(connection, settings)
        while sent < len(data):
            if control:
                control()
            if settings.xonxoff:
                paused = wait_until_resumed(
                    connection,
                    paused,
                    settings.write_timeout_s,
                    settings.port,
                    sleeper,
                    control=control,
                    flow_control=flow_control,
                )
            block = data[sent : sent + profile.chunk_size]
            try:
                written = connection.write(block)
            except (OSError, TimeoutError) as error:
                raise SerialTransmissionError(
                    f"Serial transmission to {settings.port} failed after "
                    f"{sent}/{len(data)} bytes: {error}"
                ) from error
            if written is None:
                written = len(block)
            if written <= 0:
                raise SerialTransmissionError(
                    f"Serial transmission to {settings.port} made no progress "
                    f"after {sent}/{len(data)} bytes"
                )
            sent += written
            if progress:
                progress(sent, len(data))
            if profile.inter_chunk_delay_s:
                sleeper(profile.inter_chunk_delay_s)
        try:
            connection.flush()
        except (OSError, TimeoutError) as error:
            raise SerialTransmissionError(
                f"Serial flush on {settings.port} failed after {sent}/{len(data)} bytes: {error}"
            ) from error
        return sent
    except SerialTransmissionCancelled:
        connection.reset_output_buffer()
        raise
    finally:
        connection.close()


def send_file(path, settings, profile_name="large", progress=None, connection_factory=None):
    return send_bytes(
        Path(path).read_bytes(),
        settings,
        BUFFER_PROFILES[profile_name],
        progress,
        connection_factory,
    )
