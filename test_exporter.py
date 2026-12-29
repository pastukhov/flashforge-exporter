import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from prometheus_client.parser import text_string_to_metric_families

import exporter as ff


class ExporterTests(unittest.IsolatedAsyncioTestCase):
  async def test_discovery(self):
    class Responder(asyncio.DatagramProtocol):
      def datagram_received(self, data, addr):
        packet = bytearray(140)
        if valid:
          packet[132:134] = (8899).to_bytes(2, "big")
        transport.sendto(packet, addr)
        transport.sendto(packet, addr)

    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
      Responder, local_addr=("127.0.0.1", 0))
    self.addCleanup(transport.close)
    with patch.object(ff, "PROBES", [transport.get_extra_info("sockname")]):
      valid = False
      self.assertEqual(await ff.discover(0.1), set())
      valid = True
      self.assertEqual(await ff.discover(0.1), {"127.0.0.1"})

  async def test_protocol(self):
    requests = []

    async def printer(reader, writer):
      for code, reply in [
        ("M119", "MachineStatus: BUILDING_FROM_SD\r\nLED:1 "),
        ("M105", "T0:210 /210 T1:32.5 /0 B:38/30"),
        ("M27", "SD printing byte 615/1000"),
      ]:
        requests.append(await reader.readline())
        writer.write(f"CMD {code} Received.\r\n{reply}\r\nok\r\n".encode())
      writer.close()

    async with await asyncio.start_server(printer, "127.0.0.1", 0) as server:
      data = await ff.read_printer("127.0.0.1", server.sockets[0].getsockname()[1])
    self.assertEqual(requests, [b"~M119\r\n", b"~M105\r\n", b"~M27\r\n"])
    self.assertEqual(data.progress, 0.615)
    self.assertEqual(data.led, 1)
    self.assertEqual(data.heaters["T1"], (32.5, 0))
    self.assertEqual(data.heaters["B"], (38, 30))

  async def test_scrape_during_slow_poll_and_failure(self):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def read(host):
      calls.append(host)
      if host == "slow":
        started.set()
        await release.wait()
        raise TimeoutError()
      return ff.parse("MachineStatus: READY", "T0:20 /0", "byte 0/0")

    fleet = ff.Fleet()
    with patch.object(ff, "discover", return_value={"fast", "slow"}), \
         patch.object(ff, "read_printer", read):
      async with TestClient(TestServer(ff.application(fleet))) as client:
        await asyncio.wait_for(started.wait(), 1)
        for _ in range(2):
          response = await asyncio.wait_for(client.get("/metrics"), 1)
          body = await response.text()
          self.assertEqual(response.status, 200)
          self.assertIn('flashforge_up{printer="fast"} 1.0', body)
          self.assertIn('flashforge_up{printer="slow"} 0.0', body)
          self.assertNotIn('flashforge_print_progress_ratio{', body)
          self.assertTrue(list(text_string_to_metric_families(body)))
        self.assertCountEqual(calls, ["slow", "fast"])
        release.set()
        await asyncio.sleep(0)
        self.assertIsNone(fleet.printers["slow"].reading)

  async def test_disconnect_removes_telemetry(self):
    fleet = ff.Fleet()
    fleet.printers["p"] = ff.Printer(time.monotonic(), 123,
      ff.parse("MachineStatus: READY", "T0:20 /0", "byte 0/0"))
    with patch.object(ff, "read_printer", side_effect=TimeoutError), \
         self.assertLogs(level="WARNING"):
      task = asyncio.create_task(ff.poll("p", fleet.printers["p"]))
      await asyncio.sleep(0)
      task.cancel()
      await asyncio.gather(task, return_exceptions=True)
    body = fleet.render().decode()
    self.assertIn('flashforge_up{printer="p"} 0.0', body)
    self.assertIn('flashforge_last_success_timestamp_seconds{printer="p"} 123.0', body)
    self.assertNotIn('flashforge_temperature_celsius{', body)

  async def test_shared_snapshot(self):
    with tempfile.TemporaryDirectory() as directory, \
         patch.object(ff, "HOSTS", Path(directory) / "printers"):
      ff.HOSTS.write_text("192.0.2.1\n192.0.2.2\n192.0.2.1")
      stamp, hosts = ff.snapshot()
      self.assertEqual(hosts, {"192.0.2.1", "192.0.2.2"})
      with patch("time.time", return_value=stamp + 181), self.assertRaises(OSError):
        ff.snapshot()
