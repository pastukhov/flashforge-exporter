"""Read-only FlashForge LAN exporter. All mutable state belongs to the event loop."""
import asyncio
import ipaddress
import logging
import os
import re
import socket
import sys
import time
from pathlib import Path
from dataclasses import dataclass

from aiohttp import web
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Gauge, generate_latest

PROBES = (("225.0.0.9", 19000), ("225.0.0.9", 8899), ("255.255.255.255", 48899))
DISCOVERY_INTERVAL = 60
POLL_INTERVAL = 10
EXPIRE_AFTER = 900


async def discover(window=2):
  loop = asyncio.get_running_loop()
  with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
    sock.setblocking(False)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sent = 0
    for target in PROBES:
      try:
        await loop.sock_sendto(sock, b"www.usr.cn", target)
        sent += 1
      except OSError as exc:
        logging.warning("Discovery via %s failed: %s", target, exc)
    if not sent:
      raise OSError("No discovery probe sent")
    found = set()
    try:
      async with asyncio.timeout(window):
        while True:
          data, (host, _) = await loop.sock_recvfrom(sock, 1024)
          if len(data) >= 140 and int.from_bytes(data[132:134], "big") == 8899:
            found.add(host)
    except TimeoutError:
      return found


async def query(reader, writer, code):
  writer.write(f"~{code}\r\n".encode())
  await writer.drain()
  lines = None
  for _ in range(128):
    raw = await reader.readline()
    if not raw:
      break
    line = raw.decode(errors="replace").strip()
    if line.startswith("CMD "):
      lines = [] if line.startswith(f"CMD {code} ") else None
    elif lines is not None:
      if line == "ok":
        return "\n".join(lines)
      lines.append(line)
  raise ValueError(f"Incomplete response to {code}")


@dataclass
class Reading:
  state: str
  heaters: dict[str, tuple[float, float]]
  progress: float | None
  led: int | None


def parse(status, temperatures, progress):
  state = re.search(r"^MachineStatus: *([A-Za-z0-9_ -]{1,48})$", status, re.M)
  heaters = {
    key: (float(actual), float(target))
    for key, actual, target in re.findall(
      r"\b(T\d+|B): *(-?\d+(?:\.\d+)?) */ *(-?\d+(?:\.\d+)?)", temperatures)
  }
  fraction = re.search(r"\bbyte (\d+)/(\d+)\b", progress)
  if not state or not heaters or not fraction:
    raise ValueError("Invalid printer telemetry")
  done, total = map(int, fraction.groups())
  if done > total:
    raise ValueError("Invalid print progress")
  led = re.search(r"^LED: *([01])$", status, re.M)
  return Reading(state[1].strip(), heaters, done / total if total else None,
                 int(led[1]) if led else None)


async def read_printer(host, port=8899):
  async with asyncio.timeout(5):
    reader, writer = await asyncio.open_connection(host, port, limit=4096)
    try:
      status = await query(reader, writer, "M119")
      temperatures = await query(reader, writer, "M105")
      progress = await query(reader, writer, "M27")
      return parse(status, temperatures, progress)
    finally:
      writer.close()
      await writer.wait_closed()


@dataclass
class Printer:
  last_seen: float
  last_success: float = 0
  reading: Reading | None = None


async def poll(host, printer):
  while time.monotonic() - printer.last_seen < EXPIRE_AFTER:
    try:
      printer.reading = await read_printer(host)
      printer.last_success = time.time()
      printer.last_seen = time.monotonic()
    except (OSError, ValueError) as exc:
      if printer.reading or not printer.last_success:
        logging.warning("Poll %s failed: %s", host, exc)
      printer.reading = None
    await asyncio.sleep(POLL_INTERVAL)


HOSTS = Path("/discovery/printers")


async def publish():
  while True:
    try:
      hosts = await discover()
      tmp = HOSTS.with_suffix(".tmp")
      tmp.write_text("\n".join(sorted(hosts)))
      tmp.replace(HOSTS)
    except OSError:
      logging.exception("Cannot publish discovery result")
    await asyncio.sleep(DISCOVERY_INTERVAL)


def snapshot():
  with HOSTS.open() as stream:
    timestamp = os.fstat(stream.fileno()).st_mtime
    if time.time() - timestamp > 3 * DISCOVERY_INTERVAL:
      raise OSError("Stale discovery result")
    return timestamp, {str(ipaddress.IPv4Address(line)) for line in stream.read().splitlines()}


class Fleet:
  def __init__(self, shared=False):
    self.shared = shared
    self.printers = {}
    self.last_discovery = 0

  async def run(self):
    tasks = {}
    async with asyncio.TaskGroup() as group:
      while True:
        try:
          if self.shared:
            timestamp, hosts = snapshot()
            if timestamp == self.last_discovery:
              hosts = set()
            self.last_discovery = timestamp
          else:
            hosts = await discover()
            self.last_discovery = time.time()
        except FileNotFoundError:
          hosts = set()
        except OSError as exc:
          logging.warning("Discovery failed: %s", exc)
          hosts = set()
        for host in list(tasks):
          if tasks[host].done():
            del tasks[host], self.printers[host]
        for host in hosts:
          if host not in tasks:
            logging.info("Found printer %s", host)
            printer = self.printers[host] = Printer(time.monotonic())
            tasks[host] = group.create_task(poll(host, printer))
          self.printers[host].last_seen = time.monotonic()
        await asyncio.sleep(2 if self.shared else DISCOVERY_INTERVAL)

  def render(self):
    registry = CollectorRegistry()

    def gauge(name, help_text, *labels):
      return Gauge("flashforge_" + name, help_text, labels, registry=registry)

    gauge("last_discovery_timestamp_seconds", "Last completed discovery round.").set(self.last_discovery)
    gauge("printers", "Known printers including unreachable devices.").set(len(self.printers))
    up = gauge("up", "Whether the latest poll succeeded.", "printer")
    last = gauge("last_success_timestamp_seconds", "Last successful poll or zero.", "printer")
    state = gauge("state_info", "Reported machine state.", "printer", "state")
    temp = gauge("temperature_celsius", "Measured temperature.", "printer", "heater")
    target = gauge("target_temperature_celsius", "Requested temperature.", "printer", "heater")
    progress = gauge("print_progress_ratio", "Finished fraction reported by M27.", "printer")
    led = gauge("led_on", "Printer light enabled.", "printer")
    for host, printer in self.printers.items():
      data = printer.reading
      up.labels(host).set(data is not None)
      last.labels(host).set(printer.last_success)
      if data is None:
        continue
      state.labels(host, data.state).set(1)
      for heater, (actual, goal) in data.heaters.items():
        temp.labels(host, heater).set(actual)
        target.labels(host, heater).set(goal)
      if data.progress is not None:
        progress.labels(host).set(data.progress)
      if data.led is not None:
        led.labels(host).set(data.led)
    return generate_latest(registry)


def application(fleet):
  app = web.Application()

  async def background(app):
    task = asyncio.create_task(fleet.run())
    try:
      yield
    finally:
      task.cancel()
      await asyncio.gather(task, return_exceptions=True)

  async def metrics(request):
    return web.Response(body=fleet.render(), headers={"Content-Type": CONTENT_TYPE_LATEST})

  async def health(request):
    if time.time() - fleet.last_discovery > 3 * DISCOVERY_INTERVAL:
      raise web.HTTPServiceUnavailable()
    return web.Response(text="ok\n")

  app.cleanup_ctx.append(background)
  app.router.add_get("/metrics", metrics)
  app.router.add_get("/healthz", health)
  return app


if __name__ == "__main__":
  logging.basicConfig(level=logging.INFO)
  match sys.argv[1:]:
    case ["discover"]:
      asyncio.run(publish())
    case ["check"]:
      snapshot()
    case [] | ["serve"]:
      web.run_app(application(Fleet(shared=len(sys.argv) > 1)), host="0.0.0.0",
                  port=9877, access_log=None)
    case _:
      sys.exit("Usage: exporter.py [discover|serve|check]")
