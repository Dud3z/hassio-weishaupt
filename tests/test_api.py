"""Unit tests for Weishaupt API client edge cases."""

from __future__ import annotations

import asyncio
import time
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ha_stubs  # noqa: E402  (installs the Home Assistant stand-ins)

api = ha_stubs.load("api")


class EmptyResponseClient(api.WeishauptApiClient):
    """API client test double that always returns an empty device response."""

    async def _post(self, payload: dict) -> dict | None:
        """Return the empty response that triggered issue #2."""
        return None


class ApiClientTests(unittest.IsolatedAsyncioTestCase):
    """Test API client behavior for empty device responses."""

    async def test_test_connection_returns_false_for_empty_response(self) -> None:
        """Connection test should not crash on an empty response."""
        client = EmptyResponseClient("wem-sg", "admin", "Admin123")

        self.assertFalse(await client.test_connection())



READ_PARAM = {"key": "hk1", "mi": 0x02, "mx": 0x00, "ox": 0x2533, "os": 0x02, "vs": 1}
VALUE_REPLY = {"CAPI": {"N01": {"VG": "020200253302000101"}}}  # CMD_RESPONSE, value 1
ERROR_REPLY = {"CAPI": {"N01": {"VG": "050200253302000100"}}}  # CMD_ERROR
WRITE_ACK = {"CAPI": {"N01": {"VG": "040300252002000101"}}}  # CMD_ACK


class ScriptedClient(api.WeishauptApiClient):
    """Returns (or raises) the scripted device replies in order and counts requests."""

    def __init__(self, replies: list) -> None:
        super().__init__("wem-sg", "admin", "Admin123", min_request_interval=0)
        self._replies = list(replies)
        self.sent = 0

    async def _post_once(self, payload: dict) -> dict | None:
        self.sent += 1
        reply = self._replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def end_pause(self) -> None:
        """Let the current pause run out without waiting for it."""
        self._paused_until = time.monotonic() - 1


class ApiClientBackoffTests(unittest.IsolatedAsyncioTestCase):
    """A struggling device gets a growing pause instead of an immediate retry."""

    async def test_empty_reply_pauses_and_blocks_without_sending(self) -> None:
        """After an empty reply nothing is sent until the pause is over."""
        client = ScriptedClient([None])

        with self.assertLogs("custom_components.weishaupt_wtc.api", level="WARNING"):
            with self.assertRaises(api.WeishauptEmptyResponseError):
                await client.read_parameters([READ_PARAM])

        self.assertAlmostEqual(client.pause_remaining, 120, delta=1)
        with self.assertRaises(api.WeishauptRequestBlockedError):
            await client.read_parameters([READ_PARAM])
        with self.assertRaises(api.WeishauptRequestBlockedError):
            await client.write_parameter(0x03, 0x00, 0x2520, 0x02, 1, 2)
        self.assertEqual(client.sent, 1)

    async def test_failed_batch_aborts_the_rest_of_the_poll(self) -> None:
        """The next batch would be the immediate retry that locks the WEM."""
        client = ScriptedClient([VALUE_REPLY, None, VALUE_REPLY])
        params = [dict(READ_PARAM, key=f"p{i}") for i in range(14)]

        with self.assertLogs("custom_components.weishaupt_wtc.api", level="WARNING"):
            with self.assertRaises(api.WeishauptEmptyResponseError):
                await client.read_parameters(params)

        self.assertEqual(client.sent, 2)

    async def test_pause_grows_per_failure_and_resets_on_success(self) -> None:
        """2, 4, 8, 16, then 30 min; the first healthy reply ends the backoff."""
        timeout = api.WeishauptConnectionError("timeout")
        client = ScriptedClient([timeout] * 6 + [VALUE_REPLY, timeout])
        pauses = []
        with self.assertLogs("custom_components.weishaupt_wtc.api", level="WARNING"):
            for _ in range(6):
                with self.assertRaises(api.WeishauptConnectionError):
                    await client.read_parameters([READ_PARAM])
                pauses.append(round(client.pause_remaining / 60))
                client.end_pause()

            await client.read_parameters([READ_PARAM])
            self.assertEqual(client.pause_remaining, 0)

            with self.assertRaises(api.WeishauptConnectionError):
                await client.read_parameters([READ_PARAM])

        self.assertEqual(pauses, [2, 4, 8, 16, 30, 30])
        self.assertAlmostEqual(client.pause_remaining, 120, delta=1)

    async def test_error_on_every_register_pauses(self) -> None:
        """CMD_ERROR for all registers is how a locked WEM answers."""
        client = ScriptedClient([ERROR_REPLY])

        with self.assertLogs("custom_components.weishaupt_wtc.api", level="WARNING"):
            with self.assertRaises(api.WeishauptEmptyResponseError):
                await client.read_parameters([READ_PARAM])

        self.assertGreater(client.pause_remaining, 0)

    async def test_wrong_credentials_do_not_pause(self) -> None:
        """A 401 is a configuration problem, not a struggling device."""
        client = ScriptedClient([api.WeishauptAuthError("401")])

        with self.assertRaises(api.WeishauptAuthError):
            await client.read_parameters([READ_PARAM])

        self.assertEqual(client.pause_remaining, 0)

    async def test_malformed_json_reply_pauses(self) -> None:
        """Valid JSON of the wrong shape is a failed reply, not a crash."""
        for reply in ([], "busy", {"CAPI": None}):
            client = ScriptedClient([reply])

            with self.assertLogs("custom_components.weishaupt_wtc.api", level="WARNING"):
                with self.assertRaises(api.WeishauptEmptyResponseError):
                    await client.read_parameters([READ_PARAM])

            self.assertGreater(client.pause_remaining, 0)


class ApiClientWriteThrottleTests(unittest.IsolatedAsyncioTestCase):
    """At most one write per MIN_WRITE_INTERVAL."""

    async def test_second_write_within_a_minute_is_blocked(self) -> None:
        """A blocked write sends nothing; after the interval the next one goes out."""
        client = ScriptedClient([WRITE_ACK, WRITE_ACK])

        self.assertTrue(await client.write_parameter(0x03, 0x00, 0x2520, 0x02, 1, 2))
        with self.assertRaises(api.WeishauptRequestBlockedError):
            await client.write_parameter(0x03, 0x00, 0x2520, 0x02, 1, 1)
        self.assertEqual(client.sent, 1)

        client._last_write_at -= api.MIN_WRITE_INTERVAL
        self.assertTrue(await client.write_parameter(0x03, 0x00, 0x2520, 0x02, 1, 1))
        self.assertEqual(client.sent, 2)

    async def test_write_blocked_by_a_pause_keeps_the_write_slot(self) -> None:
        """A pause that starts while the write waits for the lock sends nothing,
        so the next write must not have to wait a minute."""
        client = ScriptedClient([WRITE_ACK])

        async with client._request_lock:
            write = asyncio.ensure_future(
                client.write_parameter(0x03, 0x00, 0x2520, 0x02, 1, 2)
            )
            await asyncio.sleep(0)  # the write is now queued on the lock
            with self.assertLogs("custom_components.weishaupt_wtc.api", level="WARNING"):
                client._start_pause()
        with self.assertRaises(api.WeishauptRequestBlockedError):
            await write

        client.end_pause()
        self.assertTrue(await client.write_parameter(0x03, 0x00, 0x2520, 0x02, 1, 2))
        self.assertEqual(client.sent, 1)


class BatchCountingClient(api.WeishauptApiClient):
    """Test double that records the batch size of each request."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.batch_sizes: list[int] = []

    async def _post_once(self, payload: dict) -> dict | None:
        self.batch_sizes.append(payload["CAPI"]["NN"])
        return {"CAPI": {}}


class ApiClientBatchingTests(unittest.IsolatedAsyncioTestCase):
    """Test that reads are split into batches of MAX_PARAMS_PER_REQUEST."""

    async def test_read_parameters_splits_into_batches_of_six(self) -> None:
        """Larger batches have been observed to cause CMD_ERROR on real hardware."""
        client = BatchCountingClient(
            "wem-sg", "admin", "Admin123", min_request_interval=0
        )
        params = [
            {"key": f"p{i}", "mi": 0, "mx": 0, "ox": 0, "os": 0, "vs": 1}
            for i in range(14)
        ]

        with self.assertLogs("custom_components.weishaupt_wtc.api", level="WARNING"):
            with self.assertRaises(api.WeishauptEmptyResponseError):
                await client.read_parameters(params)  # no register answered

        self.assertEqual(client.batch_sizes, [6, 6, 2])


class ThrottlingClient(api.WeishauptApiClient):
    """Test double that returns an empty CAPI response for every request."""

    async def _post_once(self, payload: dict) -> dict:
        return {"CAPI": {}}


class ApiClientThrottleTests(unittest.IsolatedAsyncioTestCase):
    """Test that requests are spaced at least min_request_interval apart."""

    async def test_post_enforces_minimum_interval_between_requests(self) -> None:
        """Requests arriving too close together can cause CMD_ERROR responses."""
        client = ThrottlingClient(
            "wem-sg", "admin", "Admin123", min_request_interval=0.05
        )

        start = time.monotonic()
        await client._post({"a": 1})
        await client._post({"a": 2})
        await client._post({"a": 3})
        elapsed = time.monotonic() - start

        self.assertGreaterEqual(elapsed, 0.1)


class CannedResponseClient(api.WeishauptApiClient):
    """API client test double that returns one canned device response."""

    def __init__(self, response: dict) -> None:
        super().__init__("wem-sg", "admin", "Admin123")
        self._response = response

    async def _post(self, payload: dict) -> dict:
        """Return the canned response for every request."""
        return self._response


class ReadAnsweredKeysTests(unittest.IsolatedAsyncioTestCase):
    """Report which keys the device answered, so detection can tell absent from unknown."""

    async def test_error_replies_count_as_answered_silent_frames_do_not(self) -> None:
        """CMD_RESPONSE and CMD_ERROR both count as answered; a missing reply does not."""
        client = CannedResponseClient(
            {
                "CAPI": {
                    "N01": {"VG": "020200253302000101"},  # CMD_RESPONSE, value 1
                    "N02": {"VG": "050200257e0500020001"},  # CMD_ERROR, absent module
                }
            }
        )
        params = [
            {"key": "present", "mi": 0x02, "mx": 0x00, "ox": 0x2533, "os": 0x02, "vs": 1},
            {"key": "absent", "mi": 0x02, "mx": 0x01, "ox": 0x257E, "os": 0x05, "vs": 1},
            {"key": "silent", "mi": 0x02, "mx": 0x02, "ox": 0x257E, "os": 0x05, "vs": 1},
        ]

        results, answered = await client.read_parameters_with_status(params)

        self.assertEqual(set(results), {"present"})
        self.assertEqual(answered, {"present", "absent"})


class HK1RequestSizeTests(unittest.IsolatedAsyncioTestCase):
    """Read-only HK1 response length may differ from the GET request length."""

    async def test_hk1_canonical_two_byte_reply(self) -> None:
        class Capture(api.WeishauptApiClient):
            def __init__(self, reply):
                super().__init__("wem-sg", "admin", "unused", min_request_interval=0)
                self.reply = reply
                self.payloads = []

            async def _post(self, payload):
                self.payloads.append(payload)
                return self.reply

        for ox, raw in ((0x251B, 150), (0x251C, 800), (0x257B, 160)):
            with self.subTest(ox=ox):
                response = {"CAPI": {"N01": {
                    "VG": f"020200{ox:04x}020002{raw:04x}"
                }}}
                client = Capture(response)
                spec = {"key": "temperature", "mi": 2, "mx": 0,
                        "ox": ox, "os": 2, "vs": 2, "request_vs": 1}
                results, answered = await client.read_parameters_with_status([spec])
                self.assertEqual(results["temperature"]["value_int"], raw)
                self.assertEqual(answered, {"temperature"})
                self.assertEqual(client.payloads[0]["CAPI"]["N01"]["VG"],
                                 f"010200{ox:04x}02000100")

    async def test_hk1_rejects_wrong_address_or_response_length(self) -> None:
        class ReplyClient(api.WeishauptApiClient):
            async def _post(self, payload):
                return {"CAPI": {"N01": {"VG": self.frame}}}

        client = ReplyClient("wem-sg", "admin", "unused", min_request_interval=0)
        spec = {"key": "temperature", "mi": 2, "mx": 0,
                "ox": 0x251B, "os": 2, "vs": 2, "request_vs": 1}
        for frame in ("020200251c0200020096", "020200251b02000196"):
            client.frame = frame
            with self.assertRaises(api.WeishauptEmptyResponseError):
                await client.read_parameters_with_status([spec])

    async def test_ordinary_sensor_reply_is_not_filtered(self) -> None:
        """Sensors without request_vs keep accepting any response, as before."""
        class ReplyClient(api.WeishauptApiClient):
            async def _post(self, payload):
                return {"CAPI": {"N01": {"VG": self.frame}}}

        client = ReplyClient("wem-sg", "admin", "unused", min_request_interval=0)
        spec = {"key": "ordinary", "mi": 2, "mx": 0,
                "ox": 0x2533, "os": 2, "vs": 2, "request_vs": None}
        client.frame = "020200251c0200020096"
        results, answered = await client.read_parameters_with_status([spec])
        self.assertEqual(answered, {"ordinary"})


class AdaptiveBatchClient(api.WeishauptApiClient):
    """Test double: answers the first `width` frames of each request, errors the rest."""

    def __init__(self, width: int, **kwargs) -> None:
        super().__init__("wem-sg", "admin", "Admin123", min_request_interval=0, **kwargs)
        self.width = width
        self.batch_sizes: list[int] = []

    async def _post_once(self, payload: dict) -> dict:
        capi = payload["CAPI"]
        self.batch_sizes.append(capi["NN"])
        out = {}
        for i in range(capi["NN"]):
            key = f"N{i + 1:02d}"
            vg = capi[key]["VG"]
            if i < self.width:
                # Response: CMD 02, same MI/MX/OX/OS/VS, value 0x0001.
                out[key] = {"VG": "02" + vg[2:16] + "0001"}
            else:
                out[key] = {"VG": "050201257e0500020001"}
        return {"CAPI": out}


def _params(count: int) -> list[dict]:
    return [
        {"key": f"p{i}", "mi": 2, "mx": 0, "ox": 0x2500 + i, "os": 2, "vs": 1}
        for i in range(count)
    ]


class UnsupportedRegisterClient(api.WeishauptApiClient):
    """Answers every register except the given keys' OX, which get CMD_ERROR."""

    def __init__(self, unsupported_ox: set[int]) -> None:
        super().__init__("wem-sg", "admin", "Admin123", min_request_interval=0)
        self.unsupported_ox = unsupported_ox

    async def _post_once(self, payload: dict) -> dict:
        capi = payload["CAPI"]
        return {"CAPI": {
            key: {"VG": "050201257e0500020001"
                  if int(frame["VG"][6:10], 16) in self.unsupported_ox
                  else "02" + frame["VG"][2:16] + "01"}
            for key, frame in capi.items() if key != "NN"
        }}


class AdaptiveBatchSizeTests(unittest.IsolatedAsyncioTestCase):
    """Batch size starts at 6, shrinks on a narrowed reply, grows back slowly."""

    async def test_narrowed_device_shrinks_batch_size_to_answered_width(self) -> None:
        client = AdaptiveBatchClient(width=4)
        results, answered = await client.read_parameters_with_status(_params(6))
        self.assertEqual(client.batch_sizes, [6])
        self.assertEqual(client._batch_size, 4)
        self.assertEqual(set(results), {"p0", "p1", "p2", "p3"})
        self.assertEqual(answered, {"p0", "p1", "p2", "p3", "p4", "p5"})

        await client.read_parameters_with_status(_params(6))
        self.assertEqual(client.batch_sizes, [6, 4, 2])

    async def test_cut_off_keys_are_reported(self) -> None:
        client = AdaptiveBatchClient(width=4)
        await client.read_parameters_with_status(_params(6))
        self.assertEqual(client.narrowed_keys, {"p4", "p5"})

    async def test_known_unsupported_register_does_not_shrink_the_batch(self) -> None:
        client = UnsupportedRegisterClient({0x2505})
        params = _params(6)
        await client.read_parameters_with_status(params)
        self.assertEqual(client.batch_size, 5)  # ambiguous: could be narrowing

        # Asked first, the error is the register's own.
        await client.read_parameters_with_status([params[5], *params[:5]])
        self.assertEqual(client.narrowed_keys, set())

        client._batch_size = 6
        await client.read_parameters_with_status(params)
        self.assertEqual(client.batch_size, 6)
        self.assertEqual(client.narrowed_keys, set())

    async def test_healthy_device_keeps_batch_size_six(self) -> None:
        client = AdaptiveBatchClient(width=6)
        await client.read_parameters_with_status(_params(14))
        self.assertEqual(client.batch_sizes, [6, 6, 2])
        self.assertEqual(client._batch_size, 6)

    async def test_error_in_middle_of_batch_is_not_narrowing(self) -> None:
        statuses = ["value", "error", "value", "value", "value", "value"]
        self.assertIsNone(api._narrowed_width(statuses))

    async def test_no_values_or_missing_replies_are_not_narrowing(self) -> None:
        self.assertIsNone(api._narrowed_width(["error"] * 6))
        self.assertIsNone(api._narrowed_width(["value", "value", "none", "error"]))
        self.assertIsNone(api._narrowed_width(["value"] * 6))

    async def test_detection_reads_do_not_adapt(self) -> None:
        client = AdaptiveBatchClient(width=2)
        await client.read_parameters_with_status(_params(6), adapt_batch_size=False)
        self.assertEqual(client._batch_size, 6)

    async def test_batch_size_grows_back_after_clean_polls(self) -> None:
        client = AdaptiveBatchClient(width=6)
        client._batch_size = 4
        for _ in range(api.GROW_AFTER_CLEAN_POLLS - 1):
            await client.read_parameters_with_status(_params(4))
        self.assertEqual(client._batch_size, 4)
        await client.read_parameters_with_status(_params(4))
        self.assertEqual(client._batch_size, 5)

    async def test_batch_size_never_exceeds_six_or_drops_below_one(self) -> None:
        client = AdaptiveBatchClient(width=1)
        await client.read_parameters_with_status(_params(3))
        self.assertEqual(client._batch_size, 1)
        client._clean_polls = api.GROW_AFTER_CLEAN_POLLS - 1
        client._update_batch_size_after_poll(narrowed=False)
        self.assertEqual(client._batch_size, 2)
        client._batch_size = api.MAX_PARAMS_PER_REQUEST
        client._clean_polls = api.GROW_AFTER_CLEAN_POLLS - 1
        client._update_batch_size_after_poll(narrowed=False)
        self.assertEqual(client._batch_size, api.MAX_PARAMS_PER_REQUEST)


if __name__ == "__main__":
    unittest.main()
