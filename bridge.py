#!/usr/bin/env python3
"""
Brother QL Bridge - USB to Network Bridge

Exposes a USB-connected Brother QL printer (e.g., QL-570) on the network
so it can be used with network-based printing tools like InvenTree's Brother plugin.
"""

import argparse
import asyncio
import logging
import signal
import sys

import usb.core
import usb.util

import config

# Brother printer USB vendor ID
BROTHER_VENDOR_ID = 0x04F9

# Known QL printer product IDs
PRODUCT_IDS = {
    0x2015: "QL-500",
    0x2016: "QL-550",
    0x2027: "QL-560",
    0x2028: "QL-570",
    0x2029: "QL-580N",
    0x201B: "QL-650TD",
    0x2042: "QL-700",
    0x2043: "QL-710W",
    0x2044: "QL-720NW",
    0x209B: "QL-800",
    0x209C: "QL-810W",
    0x209D: "QL-820NWB",
    0x2020: "QL-1050",
    0x202A: "QL-1060N",
}

logger = logging.getLogger("brother-ql-bridge")


class _TagAdapter(logging.LoggerAdapter):
    """Prefixes log messages with a per-printer tag (e.g. '[bench-1] ')."""

    def process(self, msg, kwargs):
        tag = self.extra.get("tag")
        return (f"{tag}{msg}" if tag else msg), kwargs


def tagged_logger(name=None) -> logging.LoggerAdapter:
    return _TagAdapter(logger, {"tag": f"[{name}] " if name else ""})


def read_serial(dev) -> str | None:
    """Read a USB device's serial number string, or None if unavailable."""
    if not getattr(dev, "iSerialNumber", 0):
        return None
    try:
        return usb.util.get_string(dev, dev.iSerialNumber)
    except (usb.core.USBError, ValueError):
        return None


class PrinterUnavailableError(Exception):
    """No printer found on USB."""


class PrinterDisconnectedError(Exception):
    """Printer was lost during a write operation."""


class USBPrinter:
    """Handles USB communication with the Brother QL printer."""

    def __init__(self, device=None, serial=None, name=None):
        self._device_spec = device
        self._serial = serial
        self.name = name
        self.log = tagged_logger(name)
        self.dev = None
        self.ep_out = None
        self.ep_in = None
        self._connected = False
        self._lock = asyncio.Lock()

    @property
    def is_connected(self) -> bool:
        return self._connected and self.dev is not None and self.ep_out is not None

    def _find_device(self) -> bool:
        """Attempt to find the USB device. Returns True if found."""
        self.dev = None

        vendor = BROTHER_VENDOR_ID
        product = None
        serial = self._serial

        # Parse a usb://vid:pid[/SERIAL] device spec, if one was provided.
        if self._device_spec and self._device_spec.startswith("usb://"):
            parts = self._device_spec[6:].split(":")
            vendor = int(parts[0], 16)
            tail = parts[1].split("/")
            product = int(tail[0], 16)
            # A serial in the device spec takes precedence, matching brother_ql's
            # usb://vid:pid/SERIAL convention.
            if len(tail) > 1 and tail[1]:
                serial = tail[1]

        find_kwargs = {"idVendor": vendor}
        if product is not None:
            find_kwargs["idProduct"] = product

        if serial:
            # Same-model printers share vid:pid, so enumerate and match by serial.
            for candidate in usb.core.find(find_all=True, **find_kwargs):
                if read_serial(candidate) == serial:
                    self.dev = candidate
                    break
        else:
            self.dev = usb.core.find(**find_kwargs)

        if self.dev is None:
            if serial:
                self.log.warning(f"No Brother QL printer with serial {serial} found on USB")
            return False

        product_name = PRODUCT_IDS.get(self.dev.idProduct, f"Unknown (0x{self.dev.idProduct:04x})")
        found_serial = read_serial(self.dev)
        serial_note = f" (serial {found_serial})" if found_serial else ""
        self.log.info(f"Found printer: {product_name}{serial_note}")
        return True

    def connect(self) -> bool:
        """Initialize USB connection to the printer. Returns True on success."""
        self.disconnect()

        if not self._find_device():
            self.log.warning("No Brother QL printer found on USB")
            return False

        try:
            # Detach kernel driver if necessary
            try:
                if self.dev.is_kernel_driver_active(0):
                    self.dev.detach_kernel_driver(0)
                    self.log.debug("Detached kernel driver")
            except (usb.core.USBError, NotImplementedError):
                pass

            # Set configuration
            try:
                self.dev.set_configuration()
            except usb.core.USBError:
                pass  # Already configured

            # Get endpoints
            cfg = self.dev.get_active_configuration()
            intf = cfg[(0, 0)]

            self.ep_out = usb.util.find_descriptor(
                intf,
                custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress)
                == usb.util.ENDPOINT_OUT,
            )
            self.ep_in = usb.util.find_descriptor(
                intf,
                custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress)
                == usb.util.ENDPOINT_IN,
            )

            if self.ep_out is None:
                self.log.error("Could not find USB OUT endpoint")
                self.disconnect()
                return False

            self._connected = True
            self.log.info("USB connection established")
            return True

        except usb.core.USBError as e:
            self.log.error(f"USB connection failed: {e}")
            self.disconnect()
            return False

    def disconnect(self):
        """Release USB resources. Safe to call repeatedly."""
        self._connected = False
        self.ep_out = None
        self.ep_in = None
        if self.dev is not None:
            try:
                usb.util.dispose_resources(self.dev)
            except Exception:
                pass
            self.dev = None

    def ensure_connected(self) -> bool:
        """Return True if connected, attempting reconnect if needed."""
        if self.is_connected:
            return True
        return self.connect()

    def write_sync(self, data: bytes) -> int:
        """Write data to the printer synchronously with proper timeout."""
        if not self.ensure_connected():
            raise PrinterUnavailableError("No printer available")

        try:
            chunk_size = 32768
            total_written = 0
            for i in range(0, len(data), chunk_size):
                chunk = data[i : i + chunk_size]
                written = self.ep_out.write(chunk, timeout=15000)
                total_written += written
            return total_written
        except usb.core.USBError as e:
            self.log.error(f"USB write error: {e}")
            self.disconnect()
            raise PrinterDisconnectedError(f"Printer disconnected during write: {e}") from e

    async def write(self, data: bytes) -> int:
        """Write data to the printer asynchronously."""
        async with self._lock:
            return await asyncio.get_event_loop().run_in_executor(
                None, self.write_sync, data
            )

    def close(self):
        """Release USB resources."""
        self.disconnect()


class PrinterBridge:
    """TCP to USB bridge server."""

    def __init__(self, printer: USBPrinter, host: str, port: int):
        self.printer = printer
        self.host = host
        self.port = port
        # Share the printer's tagged logger so job lines carry the printer name.
        self.log = printer.log
        self.server = None
        self.job_count = 0
        self._job_queue = asyncio.Queue()
        self._batch_timeout = 0.5
        self._batch_task = None

    async def handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ):
        """Handle incoming print job from TCP client."""
        addr = writer.get_extra_info("peername")
        self.job_count += 1
        job_id = self.job_count
        self.log.info(f"[Job {job_id}] Connection from {addr}")

        try:
            # Buffer entire job first (Brother raster protocol works best this way)
            chunks = []
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                chunks.append(data)

            job_data = b"".join(chunks)

            if len(job_data) == 0:
                self.log.warning(f"[Job {job_id}] Skipped: empty job (0 bytes)")
                return

            self.log.info(f"[Job {job_id}] Received {len(job_data)} bytes, queuing for print...")
            await self._job_queue.put((job_id, job_data))

        except Exception as e:
            self.log.error(f"[Job {job_id}] Error receiving data: {e}")

        finally:
            writer.close()
            await writer.wait_closed()

    async def _batch_sender(self):
        """Background coroutine that drains the job queue in batches."""
        while True:
            try:
                # Wait for the first job
                first_job = await self._job_queue.get()
                batch = [first_job]

                # Collect more jobs within the batch window
                deadline = asyncio.get_event_loop().time() + self._batch_timeout
                while True:
                    remaining = deadline - asyncio.get_event_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        job = await asyncio.wait_for(
                            self._job_queue.get(), timeout=remaining
                        )
                        batch.append(job)
                    except asyncio.TimeoutError:
                        break

                job_ids = [jid for jid, _ in batch]
                combined_data = b"".join(data for _, data in batch)

                if len(batch) > 1:
                    self.log.info(
                        f"[Batch] Sending {len(batch)} jobs "
                        f"({job_ids}) as one write ({len(combined_data)} bytes)"
                    )
                else:
                    self.log.info(
                        f"[Job {job_ids[0]}] Sending {len(combined_data)} bytes to printer..."
                    )

                try:
                    await self.printer.write(combined_data)
                    for jid in job_ids:
                        self.log.info(f"[Job {jid}] Completed successfully")
                except PrinterUnavailableError:
                    for jid in job_ids:
                        self.log.warning(f"[Job {jid}] Rejected: no printer connected")
                except PrinterDisconnectedError:
                    for jid in job_ids:
                        self.log.error(f"[Job {jid}] Failed: printer disconnected during print")

            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log.error(f"[Batch sender] Unexpected error: {e}")

    async def start(self):
        """Start the bridge server."""
        self._batch_task = asyncio.create_task(self._batch_sender())

        self.server = await asyncio.start_server(
            self.handle_client, self.host, self.port
        )

        addrs = ", ".join(str(sock.getsockname()) for sock in self.server.sockets)
        self.log.info(f"Bridge server listening on {addrs}")

        async with self.server:
            await self.server.serve_forever()

    async def stop(self):
        """Stop the bridge server."""
        if self._batch_task:
            self._batch_task.cancel()
            try:
                await self._batch_task
            except asyncio.CancelledError:
                pass
        if self.server:
            self.server.close()
            await self.server.wait_closed()


def list_printers():
    """Print every connected Brother QL printer with its serial and USB address."""
    devices = list(usb.core.find(find_all=True, idVendor=BROTHER_VENDOR_ID))
    if not devices:
        print("No Brother QL printers found on USB.")
        return

    print(f"Found {len(devices)} Brother printer(s):\n")
    for dev in devices:
        model = PRODUCT_IDS.get(dev.idProduct, f"Unknown (0x{dev.idProduct:04x})")
        serial = read_serial(dev) or "<unavailable>"
        print(f"  {model}")
        print(f"    serial : {serial}")
        print(f"    usb    : bus {dev.bus} address {dev.address} "
              f"(usb://0x{dev.idVendor:04x}:0x{dev.idProduct:04x})")
        print()

    print("Add entries to PRINTERS in config.py, e.g.:")
    print("  PRINTERS = [")
    for i, dev in enumerate(devices):
        serial = read_serial(dev) or "REPLACE_ME"
        print(f'      {{"name": "printer-{i + 1}", "port": {9100 + i}, "serial": "{serial}"}},')
    print("  ]")


def build_bridges(args):
    """Build (printer, bridge) pairs from config.PRINTERS, or a single legacy bridge."""
    configured = getattr(config, "PRINTERS", None) or []

    if not configured:
        # Legacy single-printer mode: CLI args / config defaults.
        printer = USBPrinter(args.device)
        return [(printer, PrinterBridge(printer, args.host, args.port))]

    bridges = []
    for entry in configured:
        name = entry.get("name")
        printer = USBPrinter(
            device=entry.get("device"),
            serial=entry.get("serial"),
            name=name,
        )
        bridge = PrinterBridge(printer, args.host, entry["port"])
        bridges.append((printer, bridge))
    return bridges


async def main():
    parser = argparse.ArgumentParser(
        description="Bridge one or more USB Brother QL printers to the network"
    )
    parser.add_argument(
        "-p", "--port",
        type=int,
        default=config.TCP_PORT,
        help=f"TCP port for single-printer mode (default: {config.TCP_PORT}). "
             "Ignored when config.PRINTERS is set."
    )
    parser.add_argument(
        "-H", "--host",
        default=config.TCP_HOST,
        help=f"Host/IP to bind to (default: {config.TCP_HOST})"
    )
    parser.add_argument(
        "-d", "--device",
        default=config.USB_DEVICE,
        help="USB device (e.g., usb://0x04f9:0x2028). Auto-detect if not specified"
    )
    parser.add_argument(
        "-l", "--list",
        action="store_true",
        help="List connected Brother QL printers (with serials) and exit"
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable verbose logging"
    )
    args = parser.parse_args()

    # Setup logging
    log_level = logging.DEBUG if args.verbose else getattr(logging, config.LOG_LEVEL)
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    if args.list:
        list_printers()
        return

    bridges = build_bridges(args)
    logger.info(f"Starting {len(bridges)} printer bridge(s)")

    # Connect each printer (never exits — printers may appear later)
    for printer, _ in bridges:
        if printer.connect():
            printer.log.info("Printer ready")
        else:
            printer.log.warning(
                "No printer detected at startup — will retry on first print job"
            )

    # Handle shutdown signals: stop every bridge.
    loop = asyncio.get_event_loop()

    def shutdown():
        logger.info("Shutting down...")
        for _, bridge in bridges:
            loop.create_task(bridge.stop())

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown)

    try:
        await asyncio.gather(*(bridge.start() for _, bridge in bridges))
    except asyncio.CancelledError:
        pass
    finally:
        for printer, _ in bridges:
            printer.close()
        logger.info("Bridge stopped")


if __name__ == "__main__":
    asyncio.run(main())
