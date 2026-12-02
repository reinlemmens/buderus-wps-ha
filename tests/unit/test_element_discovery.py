"""Unit tests for element list discovery protocol parsing.

Tests the ElementListParser class that parses CAN responses from the heat pump's
element list discovery protocol.

Protocol Reference: FHEM 26_KM273v018.pm lines 2052-2164
"""

import pytest
from buderus_wps.element_discovery import DiscoveredElement, ElementListParser


class TestParseCountResponse:
    """Tests for ElementListParser.parse_count_response()"""

    def test_parse_valid_count_response(self):
        """Parse element count from T09FD7FE0 response."""
        # Response format: T09FD7FE0 + DLC + count (4 bytes big-endian in data)
        # Example: count = 1789 (0x06FD) parameters
        parser = ElementListParser()

        # CAN ID 0x09FD7FE0, DLC=4, data=0x000006FD (1789)
        can_id = 0x09FD7FE0
        data = bytes([0x00, 0x00, 0x06, 0xFD])

        count = parser.parse_count_response(can_id, data)
        assert count == 1789

    def test_parse_count_wrong_can_id(self):
        """Reject response with wrong CAN ID."""
        parser = ElementListParser()

        # Wrong CAN ID (should be 0x09FD7FE0)
        can_id = 0x04003FE0
        data = bytes([0x00, 0x00, 0x06, 0xFD])

        with pytest.raises(ValueError, match="Unexpected CAN ID"):
            parser.parse_count_response(can_id, data)

    def test_parse_count_short_data(self):
        """Reject response with insufficient data bytes."""
        parser = ElementListParser()

        can_id = 0x09FD7FE0
        data = bytes([0x00, 0x06])  # Only 2 bytes, need at least 4

        with pytest.raises(ValueError, match="Insufficient data"):
            parser.parse_count_response(can_id, data)

    def test_parse_count_zero(self):
        """Handle zero element count."""
        parser = ElementListParser()

        can_id = 0x09FD7FE0
        data = bytes([0x00, 0x00, 0x00, 0x00])

        count = parser.parse_count_response(can_id, data)
        assert count == 0


class TestParseDataChunk:
    """Tests for ElementListParser.parse_data_chunk()"""

    def test_parse_single_element(self):
        """Parse a single element from data chunk."""
        parser = ElementListParser()

        # Element format (18 bytes header + name):
        # - Bytes 0-1: idx (uint16 big-endian)
        # - Bytes 2-8: extid (7 bytes)
        # - Bytes 9-12: max (int32 big-endian, signed)
        # - Bytes 13-16: min (int32 big-endian, signed)
        # - Byte 17: name_length
        # - Bytes 18+: name (name_length-1 bytes, null-terminated in original)

        # Example: XDHW_TIME, idx=2475, max=48, min=0
        idx_bytes = (2475).to_bytes(2, "big")  # 0x09AB
        extid = bytes.fromhex("E1263DCA71010F")  # 7 bytes
        max_val = (48).to_bytes(4, "big", signed=True)
        min_val = (0).to_bytes(4, "big", signed=True)
        name = b"XDHW_TIME"
        name_len = bytes([len(name) + 1])  # +1 for original null terminator

        data = idx_bytes + extid + max_val + min_val + name_len + name + b"\x00"

        elements = parser.parse_data_chunk(data)

        assert len(elements) == 1
        elem = elements[0]
        assert elem.idx == 2475
        assert elem.extid == "E1263DCA71010F"
        assert elem.max_value == 48
        assert elem.min_value == 0
        assert elem.text == "XDHW_TIME"

    def test_parse_multiple_elements(self):
        """Parse multiple elements from a single data chunk."""
        parser = ElementListParser()

        def make_element(
            idx: int, name: str, max_val: int = 100, min_val: int = 0
        ) -> bytes:
            idx_bytes = idx.to_bytes(2, "big")
            extid = bytes([0x00] * 7)  # Dummy extid
            max_bytes = max_val.to_bytes(4, "big", signed=True)
            min_bytes = min_val.to_bytes(4, "big", signed=True)
            name_bytes = name.encode("ascii")
            name_len = bytes([len(name_bytes) + 1])
            return (
                idx_bytes
                + extid
                + max_bytes
                + min_bytes
                + name_len
                + name_bytes
                + b"\x00"
            )

        data = (
            make_element(100, "PARAM_A")
            + make_element(101, "PARAM_B")
            + make_element(102, "PARAM_C")
        )

        elements = parser.parse_data_chunk(data)

        assert len(elements) == 3
        assert elements[0].idx == 100
        assert elements[0].text == "PARAM_A"
        assert elements[1].idx == 101
        assert elements[1].text == "PARAM_B"
        assert elements[2].idx == 102
        assert elements[2].text == "PARAM_C"

    def test_parse_negative_min_value(self):
        """Parse element with negative min value (signed int32)."""
        parser = ElementListParser()

        idx_bytes = (11).to_bytes(2, "big")
        extid = bytes.fromhex("E555E4E11002E9")
        max_val = (40).to_bytes(4, "big", signed=True)
        min_val = (-30).to_bytes(4, "big", signed=True)  # Negative!
        name = b"ADDITIONAL_BLOCK_HIGH_T2_TEMP"
        name_len = bytes([len(name) + 1])

        data = idx_bytes + extid + max_val + min_val + name_len + name + b"\x00"

        elements = parser.parse_data_chunk(data)

        assert len(elements) == 1
        assert elements[0].min_value == -30
        assert elements[0].max_value == 40

    def test_parse_empty_data(self):
        """Handle empty data chunk."""
        parser = ElementListParser()

        elements = parser.parse_data_chunk(b"")
        assert elements == []

    def test_parse_incomplete_header(self):
        """Handle truncated data with incomplete header."""
        parser = ElementListParser()

        # Only 10 bytes, but header needs 18
        incomplete_data = bytes([0x00] * 10)

        # Should return empty list (incomplete element ignored)
        elements = parser.parse_data_chunk(incomplete_data)
        assert elements == []


class TestParseMalformedData:
    """Tests for malformed element data handling."""

    def test_invalid_name_length_too_large(self):
        """Handle name_length larger than remaining data."""
        parser = ElementListParser()

        idx_bytes = (100).to_bytes(2, "big")
        extid = bytes([0x00] * 7)
        max_val = (100).to_bytes(4, "big", signed=True)
        min_val = (0).to_bytes(4, "big", signed=True)
        name_len = bytes([255])  # Way too large
        name = b"SHORT"

        data = idx_bytes + extid + max_val + min_val + name_len + name + b"\x00"

        # Should skip malformed element and continue
        elements = parser.parse_data_chunk(data)
        assert elements == []

    def test_zero_name_length(self):
        """Handle element with zero name length."""
        parser = ElementListParser()

        idx_bytes = (100).to_bytes(2, "big")
        extid = bytes([0x00] * 7)
        max_val = (100).to_bytes(4, "big", signed=True)
        min_val = (0).to_bytes(4, "big", signed=True)
        name_len = bytes([0])  # Zero length

        data = idx_bytes + extid + max_val + min_val + name_len

        # Should skip element with empty name
        elements = parser.parse_data_chunk(data)
        assert elements == []

    def test_non_ascii_name(self):
        """Handle element with non-ASCII characters in name."""
        parser = ElementListParser()

        idx_bytes = (100).to_bytes(2, "big")
        extid = bytes([0x00] * 7)
        max_val = (100).to_bytes(4, "big", signed=True)
        min_val = (0).to_bytes(4, "big", signed=True)
        name = bytes([0x80, 0x81, 0x82])  # Non-ASCII
        name_len = bytes([len(name) + 1])

        data = idx_bytes + extid + max_val + min_val + name_len + name + b"\x00"

        # Should handle gracefully (decode with 'replace' or skip)
        elements = parser.parse_data_chunk(data)
        # Either skipped or decoded with replacement chars
        assert len(elements) <= 1


class TestDiscoveredElement:
    """Tests for DiscoveredElement dataclass."""

    def test_discovered_element_creation(self):
        """Create DiscoveredElement with all fields."""
        elem = DiscoveredElement(
            idx=2475,
            extid="E1263DCA71010F",
            text="XDHW_TIME",
            min_value=0,
            max_value=48,
        )

        assert elem.idx == 2475
        assert elem.extid == "E1263DCA71010F"
        assert elem.text == "XDHW_TIME"
        assert elem.min_value == 0
        assert elem.max_value == 48

    def test_discovered_element_can_id_calculation(self):
        """Calculate CAN ID from idx using formula: 0x04003FE0 | (idx << 14)."""
        elem = DiscoveredElement(
            idx=2475,
            extid="E1263DCA71010F",
            text="XDHW_TIME",
            min_value=0,
            max_value=48,
        )

        expected_can_id = 0x04003FE0 | (2475 << 14)
        assert elem.can_id == expected_can_id
        assert elem.can_id == 0x066AFFE0


class TestElementDiscovery:
    """Tests for ElementDiscovery orchestration class."""

    def test_request_element_count_success(self):
        """Successfully request element count."""
        from unittest.mock import Mock

        from buderus_wps.can_message import CANMessage
        from buderus_wps.element_discovery import (
            ELEMENT_COUNT_RESPONSE_ID,
            ElementDiscovery,
        )

        # Mock adapter with successful response
        adapter = Mock()
        response = CANMessage(
            arbitration_id=ELEMENT_COUNT_RESPONSE_ID,
            data=bytes([0x00, 0x00, 0x06, 0xFD]),  # count = 1789
            is_extended_id=True,
        )
        adapter.send_frame.return_value = response

        discovery = ElementDiscovery(adapter)
        count = discovery.request_element_count()

        assert count == 1789
        adapter.send_frame.assert_called_once()

    def test_request_element_count_timeout(self):
        """Handle timeout when requesting element count."""
        from unittest.mock import Mock

        from buderus_wps.element_discovery import ElementDiscovery
        from buderus_wps.exceptions import DeviceCommunicationError, TimeoutError

        adapter = Mock()
        adapter.send_frame.side_effect = TimeoutError("Test timeout")

        discovery = ElementDiscovery(adapter)

        with pytest.raises(DeviceCommunicationError, match="No valid response"):
            discovery.request_element_count()

    def test_request_data_chunk_success(self):
        """Successfully request element data chunk."""
        from unittest.mock import Mock

        from buderus_wps.element_discovery import ElementDiscovery

        # Mock adapter returning element data
        adapter = Mock()
        adapter.receive_stream.return_value = bytes([0x00] * 100)

        discovery = ElementDiscovery(adapter)
        data = discovery.request_data_chunk(offset=0, size=4096)

        assert len(data) == 100
        assert adapter.send_frame_nowait.call_count == 2
        adapter.receive_stream.assert_called_once()

    def test_discover_full_flow(self):
        """Test complete discovery flow with mocked adapter."""
        from unittest.mock import Mock

        from buderus_wps.can_message import CANMessage
        from buderus_wps.element_discovery import (
            ELEMENT_COUNT_RESPONSE_ID,
            ElementDiscovery,
        )

        # Create mock element data (2 elements)
        def make_element(idx: int, name: str) -> bytes:
            idx_bytes = idx.to_bytes(2, "big")
            extid = bytes([0x00] * 7)
            max_bytes = (100).to_bytes(4, "big", signed=True)
            min_bytes = (0).to_bytes(4, "big", signed=True)
            name_bytes = name.encode("ascii")
            name_len = bytes([len(name_bytes) + 1])
            return (
                idx_bytes
                + extid
                + max_bytes
                + min_bytes
                + name_len
                + name_bytes
                + b"\x00"
            )

        element_data = make_element(100, "PARAM_A") + make_element(101, "PARAM_B")

        # Mock adapter
        adapter = Mock()

        # First call: element count response
        count_response = CANMessage(
            arbitration_id=ELEMENT_COUNT_RESPONSE_ID,
            data=len(element_data).to_bytes(4, "big"),
            is_extended_id=True,
        )
        adapter.send_frame.return_value = count_response

        # Second call: data chunk
        adapter.receive_stream.return_value = element_data

        discovery = ElementDiscovery(adapter)
        elements = discovery.discover()

        assert len(elements) == 2
        assert elements[0].idx == 100
        assert elements[0].text == "PARAM_A"
        assert elements[1].idx == 101
        assert elements[1].text == "PARAM_B"

    def test_discover_with_cache_saves_file(self, tmp_path):
        """Test that discover_with_cache saves elements to JSON file."""
        import json
        from unittest.mock import Mock

        from buderus_wps.can_message import CANMessage
        from buderus_wps.element_discovery import (
            ELEMENT_COUNT_RESPONSE_ID,
            ElementDiscovery,
        )

        def make_element(idx: int, name: str) -> bytes:
            idx_bytes = idx.to_bytes(2, "big")
            extid = bytes([0xAA] * 7)
            max_bytes = (100).to_bytes(4, "big", signed=True)
            min_bytes = (0).to_bytes(4, "big", signed=True)
            name_bytes = name.encode("ascii")
            name_len = bytes([len(name_bytes) + 1])
            return (
                idx_bytes
                + extid
                + max_bytes
                + min_bytes
                + name_len
                + name_bytes
                + b"\x00"
            )

        element_data = make_element(42, "TEST_PARAM")

        adapter = Mock()
        count_response = CANMessage(
            arbitration_id=ELEMENT_COUNT_RESPONSE_ID,
            data=len(element_data).to_bytes(4, "big"),
            is_extended_id=True,
        )
        adapter.send_frame.return_value = count_response
        adapter.receive_stream.return_value = element_data

        cache_file = tmp_path / "cache.json"

        discovery = ElementDiscovery(adapter)
        elements = discovery.discover_with_cache(str(cache_file))

        assert len(elements) == 1
        assert elements[0].text == "TEST_PARAM"
        assert cache_file.exists()

        # Verify cache file content (version 2 format)
        with open(cache_file) as f:
            cache_data = json.load(f)
        assert cache_data["version"] == 2
        assert cache_data["reported_bytes"] == len(element_data)
        assert cache_data["actual_bytes"] == len(element_data)
        assert cache_data["actual_count"] == 1
        assert cache_data["complete"] is True
        assert cache_data["elements"][0]["text"] == "TEST_PARAM"

    def test_discover_with_cache_loads_existing(self, tmp_path):
        """Test that discover_with_cache loads from existing cache file."""
        import json
        from unittest.mock import Mock

        from buderus_wps.element_discovery import ElementDiscovery

        cache_file = tmp_path / "cache.json"
        cache_data = {
            "version": 1,
            "count": 1,
            "elements": [
                {
                    "idx": 99,
                    "extid": "AABBCCDD001122",
                    "text": "CACHED_PARAM",
                    "min_value": -10,
                    "max_value": 50,
                }
            ],
        }
        with open(cache_file, "w") as f:
            json.dump(cache_data, f)

        adapter = Mock()  # Should not be called

        discovery = ElementDiscovery(adapter)
        elements = discovery.discover_with_cache(str(cache_file), refresh=False)

        assert len(elements) == 1
        assert elements[0].text == "CACHED_PARAM"
        assert elements[0].idx == 99
        adapter.send_frame.assert_not_called()  # Cache was used

    def test_discover_with_cache_refresh_ignores_existing(self, tmp_path):
        """Test that refresh=True performs fresh discovery."""
        import json
        from unittest.mock import Mock

        from buderus_wps.can_message import CANMessage
        from buderus_wps.element_discovery import (
            ELEMENT_COUNT_RESPONSE_ID,
            ElementDiscovery,
        )

        def make_element(idx: int, name: str) -> bytes:
            idx_bytes = idx.to_bytes(2, "big")
            extid = bytes([0x00] * 7)
            max_bytes = (100).to_bytes(4, "big", signed=True)
            min_bytes = (0).to_bytes(4, "big", signed=True)
            name_bytes = name.encode("ascii")
            name_len = bytes([len(name_bytes) + 1])
            return (
                idx_bytes
                + extid
                + max_bytes
                + min_bytes
                + name_len
                + name_bytes
                + b"\x00"
            )

        # Create cache with old data
        cache_file = tmp_path / "cache.json"
        with open(cache_file, "w") as f:
            json.dump({"elements": [{"text": "OLD_PARAM"}]}, f)

        # Setup adapter to return fresh data
        adapter = Mock()
        fresh_data = make_element(200, "NEW_PARAM")
        count_response = CANMessage(
            arbitration_id=ELEMENT_COUNT_RESPONSE_ID,
            data=len(fresh_data).to_bytes(4, "big"),
            is_extended_id=True,
        )
        adapter.send_frame.return_value = count_response
        adapter.receive_stream.return_value = fresh_data

        discovery = ElementDiscovery(adapter)
        elements = discovery.discover_with_cache(str(cache_file), refresh=True)

        assert len(elements) == 1
        assert elements[0].text == "NEW_PARAM"  # Fresh data, not cached
        adapter.send_frame.assert_called_once()  # Discovery was performed

    def test_discover_with_cache_incomplete_forces_refresh(self, tmp_path):
        """Test that incomplete cache forces a refresh."""
        import json
        from unittest.mock import Mock

        from buderus_wps.can_message import CANMessage
        from buderus_wps.element_discovery import (
            ELEMENT_COUNT_RESPONSE_ID,
            ElementDiscovery,
        )

        def make_element(idx: int, name: str) -> bytes:
            idx_bytes = idx.to_bytes(2, "big")
            extid = bytes([0x00] * 7)
            max_bytes = (100).to_bytes(4, "big", signed=True)
            min_bytes = (0).to_bytes(4, "big", signed=True)
            name_bytes = name.encode("ascii")
            name_len = bytes([len(name_bytes) + 1])
            return (
                idx_bytes
                + extid
                + max_bytes
                + min_bytes
                + name_len
                + name_bytes
                + b"\x00"
            )

        # Create cache with incomplete discovery (complete=False)
        cache_file = tmp_path / "cache.json"
        cache_data = {
            "version": 2,
            "timestamp_unix": 0,
            "reported_count": 100,
            "actual_count": 50,
            "complete": False,  # Mark as incomplete
            "elements": [
                {
                    "idx": 99,
                    "extid": "AABBCCDD001122",
                    "text": "OLD_PARAM",
                    "min_value": 0,
                    "max_value": 100,
                }
            ],
        }
        with open(cache_file, "w") as f:
            json.dump(cache_data, f)

        # Setup adapter to return fresh data
        adapter = Mock()
        fresh_data = make_element(200, "FRESH_PARAM")
        count_response = CANMessage(
            arbitration_id=ELEMENT_COUNT_RESPONSE_ID,
            data=len(fresh_data).to_bytes(4, "big"),
            is_extended_id=True,
        )
        adapter.send_frame.return_value = count_response
        adapter.receive_stream.return_value = fresh_data

        discovery = ElementDiscovery(adapter)
        elements = discovery.discover_with_cache(str(cache_file), refresh=False)

        # Should have used fresh data despite refresh=False
        assert len(elements) == 1
        assert elements[0].text == "FRESH_PARAM"
        adapter.send_frame.assert_called()  # Discovery was performed


class TestDiscoveryIncompleteError:
    """Tests for DiscoveryIncompleteError exception."""

    def test_incomplete_error_attributes(self):
        """Test DiscoveryIncompleteError has correct attributes."""
        from buderus_wps.exceptions import DiscoveryIncompleteError

        err = DiscoveryIncompleteError(50, 100)

        assert err.actual_count == 50
        assert err.reported_count == 100
        assert err.completion_ratio == 0.5
        assert "50/100" in str(err)
        assert "50.0%" in str(err)

    def test_discover_raises_on_incomplete(self):
        """Test that discover() raises DiscoveryIncompleteError below threshold."""
        from unittest.mock import Mock

        from buderus_wps.can_message import CANMessage
        from buderus_wps.element_discovery import (
            ELEMENT_COUNT_RESPONSE_ID,
            ElementDiscovery,
        )
        from buderus_wps.exceptions import DiscoveryIncompleteError

        def make_element(idx: int, name: str) -> bytes:
            idx_bytes = idx.to_bytes(2, "big")
            extid = bytes([0x00] * 7)
            max_bytes = (100).to_bytes(4, "big", signed=True)
            min_bytes = (0).to_bytes(4, "big", signed=True)
            name_bytes = name.encode("ascii")
            name_len = bytes([len(name_bytes) + 1])
            return (
                idx_bytes
                + extid
                + max_bytes
                + min_bytes
                + name_len
                + name_bytes
                + b"\x00"
            )

        # Setup: device reports 1000 bytes, but we only get a single element
        adapter = Mock()
        count_response = CANMessage(
            arbitration_id=ELEMENT_COUNT_RESPONSE_ID,
            data=bytes([0x00, 0x00, 0x03, 0xE8]),  # reported bytes = 1000
            is_extended_id=True,
        )
        adapter.send_frame.return_value = count_response

        # Return only 1 element worth of data (short chunk signals completion)
        element_data = make_element(1, "ONLY_ONE")
        adapter.receive_stream.return_value = element_data

        discovery = ElementDiscovery(adapter)

        # Should raise because received bytes << reported bytes
        with pytest.raises(DiscoveryIncompleteError) as exc_info:
            discovery.discover(min_completion_ratio=0.95)

        assert exc_info.value.actual_count == len(element_data)
        assert exc_info.value.reported_count == 1000

    def test_discover_accepts_above_threshold(self):
        """Test that discover() accepts results above threshold."""
        from unittest.mock import Mock

        from buderus_wps.can_message import CANMessage
        from buderus_wps.element_discovery import (
            ELEMENT_COUNT_RESPONSE_ID,
            ElementDiscovery,
        )

        def make_element(idx: int, name: str) -> bytes:
            idx_bytes = idx.to_bytes(2, "big")
            extid = bytes([0x00] * 7)
            max_bytes = (100).to_bytes(4, "big", signed=True)
            min_bytes = (0).to_bytes(4, "big", signed=True)
            name_bytes = name.encode("ascii")
            name_len = bytes([len(name_bytes) + 1])
            return (
                idx_bytes
                + extid
                + max_bytes
                + min_bytes
                + name_len
                + name_bytes
                + b"\x00"
            )

        adapter = Mock()
        element_data = make_element(1, "PARAM_A") + make_element(2, "PARAM_B")
        count_response = CANMessage(
            arbitration_id=ELEMENT_COUNT_RESPONSE_ID,
            data=len(element_data).to_bytes(4, "big"),
            is_extended_id=True,
        )
        adapter.send_frame.return_value = count_response
        adapter.receive_stream.return_value = element_data

        discovery = ElementDiscovery(adapter)

        # Should succeed - 2/2 = 100% >= 95%
        elements = discovery.discover(min_completion_ratio=0.95)
        assert len(elements) == 2


class TestDiscoveryRequiredError:
    """Tests for DiscoveryRequiredError exception."""

    def test_discovery_required_error_attributes(self):
        """Test DiscoveryRequiredError has correct attributes."""
        from buderus_wps.exceptions import DiscoveryRequiredError

        err = DiscoveryRequiredError("CAN bus timeout")

        assert err.reason == "CAN bus timeout"
        assert "CAN bus timeout" in str(err)
        assert "Discovery required but failed" in str(err)
        assert "Ensure CAN adapter" in str(err)


class TestFailFastBehavior:
    """Tests for fail-fast behavior when no cache exists."""

    def test_fail_fast_no_cache_discovery_fails(self, tmp_path):
        """Test that discovery fails fast when no cache and discovery fails."""
        from unittest.mock import Mock

        from buderus_wps.element_discovery import ElementDiscovery
        from buderus_wps.exceptions import DiscoveryRequiredError, TimeoutError

        # Setup: adapter always fails
        adapter = Mock()
        adapter.send_frame.side_effect = TimeoutError("Test timeout")

        cache_file = tmp_path / "nonexistent_cache.json"
        assert not cache_file.exists()

        discovery = ElementDiscovery(adapter)

        # Should raise DiscoveryRequiredError because no cache exists
        with pytest.raises(DiscoveryRequiredError) as exc_info:
            discovery.discover_with_cache(str(cache_file), max_retries=1)

        assert "Test timeout" in str(exc_info.value)

    def test_cache_only_fallback_when_cache_exists(self, tmp_path):
        """Test that discovery falls back to cache when cache exists but discovery fails."""
        import json
        from unittest.mock import Mock

        from buderus_wps.element_discovery import ElementDiscovery
        from buderus_wps.exceptions import TimeoutError

        # Setup: create valid cache
        cache_file = tmp_path / "cache.json"
        cache_data = {
            "version": 2,
            "timestamp_unix": 0,  # Old but complete
            "complete": True,
            "reported_bytes": 100,
            "actual_bytes": 100,
            "elements": [
                {
                    "idx": 42,
                    "extid": "AABBCCDD001122",
                    "text": "CACHED_PARAM",
                    "min_value": 0,
                    "max_value": 100,
                }
            ],
        }
        with open(cache_file, "w") as f:
            json.dump(cache_data, f)

        # Setup: adapter fails
        adapter = Mock()
        adapter.send_frame.side_effect = TimeoutError("Test timeout")

        discovery = ElementDiscovery(adapter)

        # Should NOT raise - falls back to cache
        elements = discovery.discover_with_cache(
            str(cache_file),
            max_retries=1,
            max_cache_age=1.0,  # Force refresh attempt (cache is old)
        )

        # Should return cached element
        assert len(elements) == 1
        assert elements[0].text == "CACHED_PARAM"
        assert elements[0].idx == 42

    def test_incomplete_cache_not_used_as_fallback(self, tmp_path):
        """Test that incomplete cache is not used as fallback."""
        import json
        from unittest.mock import Mock

        from buderus_wps.element_discovery import ElementDiscovery
        from buderus_wps.exceptions import DiscoveryRequiredError, TimeoutError

        # Setup: create INCOMPLETE cache
        cache_file = tmp_path / "cache.json"
        cache_data = {
            "version": 2,
            "timestamp_unix": 0,
            "complete": False,  # Incomplete!
            "reported_bytes": 100,
            "actual_bytes": 50,
            "elements": [
                {
                    "idx": 42,
                    "extid": "AABBCCDD001122",
                    "text": "INCOMPLETE_PARAM",
                    "min_value": 0,
                    "max_value": 100,
                }
            ],
        }
        with open(cache_file, "w") as f:
            json.dump(cache_data, f)

        # Setup: adapter fails
        adapter = Mock()
        adapter.send_frame.side_effect = TimeoutError("Test timeout")

        discovery = ElementDiscovery(adapter)

        # Should raise DiscoveryRequiredError - incomplete cache is not valid fallback
        with pytest.raises(DiscoveryRequiredError):
            discovery.discover_with_cache(str(cache_file), max_retries=1)


class TestCacheSizeCheck:
    """verify_size=True: keep the cache as long as the pump reports the same size.

    A full element-list download coincides with "Tripped underfloor temperature
    limiter" alarms on the mixing modules (issue #24), so the cache must not be
    refreshed on a timer. A one-frame size request decides instead.
    """

    @staticmethod
    def _write_cache(path, reported_bytes=76279, timestamp_unix=0):
        import json

        cache_data = {
            "version": 2,
            "timestamp_unix": timestamp_unix,
            "complete": True,
            "elements": [
                {
                    "idx": 42,
                    "extid": "AABBCCDD001122",
                    "text": "CACHED_PARAM",
                    "min_value": 0,
                    "max_value": 100,
                }
            ],
        }
        if reported_bytes is not None:
            cache_data["reported_bytes"] = reported_bytes
            cache_data["actual_bytes"] = reported_bytes
        with open(path, "w") as f:
            json.dump(cache_data, f)

    @staticmethod
    def _count_response(count):
        from buderus_wps.can_message import CANMessage
        from buderus_wps.element_discovery import ELEMENT_COUNT_RESPONSE_ID

        return CANMessage(
            arbitration_id=ELEMENT_COUNT_RESPONSE_ID,
            data=count.to_bytes(4, "big"),
            is_extended_id=True,
        )

    @staticmethod
    def _fresh():
        from buderus_wps.element_discovery import DiscoveredElement

        return [DiscoveredElement(7, "00112233445566", "FRESH_PARAM", 0, 1)]

    def test_same_size_uses_old_cache_without_full_discovery(self, tmp_path):
        from unittest.mock import Mock, patch

        from buderus_wps.element_discovery import ElementDiscovery

        cache_file = tmp_path / "cache.json"
        self._write_cache(cache_file, reported_bytes=76279, timestamp_unix=0)
        adapter = Mock()
        adapter.send_frame.return_value = self._count_response(76279)
        discovery = ElementDiscovery(adapter)

        with patch.object(discovery, "discover") as full_discover:
            elements = discovery.discover_with_cache(str(cache_file), verify_size=True)

        full_discover.assert_not_called()
        assert adapter.send_frame.call_count == 1
        assert [e.text for e in elements] == ["CACHED_PARAM"]

    def test_size_change_triggers_full_discovery(self, tmp_path):
        from unittest.mock import Mock, patch

        from buderus_wps.element_discovery import ElementDiscovery

        cache_file = tmp_path / "cache.json"
        self._write_cache(cache_file, reported_bytes=76279)
        adapter = Mock()
        adapter.send_frame.return_value = self._count_response(80000)
        discovery = ElementDiscovery(adapter)

        with patch.object(
            discovery, "discover", return_value=self._fresh()
        ) as full_discover:
            elements = discovery.discover_with_cache(str(cache_file), verify_size=True)

        full_discover.assert_called_once()
        assert [e.text for e in elements] == ["FRESH_PARAM"]

    def test_size_request_failure_keeps_cache(self, tmp_path):
        from unittest.mock import Mock, patch

        from buderus_wps.element_discovery import ElementDiscovery
        from buderus_wps.exceptions import TimeoutError

        cache_file = tmp_path / "cache.json"
        self._write_cache(cache_file)
        adapter = Mock()
        adapter.send_frame.side_effect = TimeoutError("no answer")
        discovery = ElementDiscovery(adapter)

        with patch.object(discovery, "discover") as full_discover:
            elements = discovery.discover_with_cache(str(cache_file), verify_size=True)

        full_discover.assert_not_called()
        assert [e.text for e in elements] == ["CACHED_PARAM"]

    def test_cache_without_size_triggers_full_discovery(self, tmp_path):
        from unittest.mock import Mock, patch

        from buderus_wps.element_discovery import ElementDiscovery

        cache_file = tmp_path / "cache.json"
        self._write_cache(cache_file, reported_bytes=None)
        adapter = Mock()
        adapter.send_frame.return_value = self._count_response(76279)
        discovery = ElementDiscovery(adapter)

        with patch.object(
            discovery, "discover", return_value=self._fresh()
        ) as full_discover:
            elements = discovery.discover_with_cache(str(cache_file), verify_size=True)

        full_discover.assert_called_once()
        assert [e.text for e in elements] == ["FRESH_PARAM"]

    def test_refresh_overrides_size_check(self, tmp_path):
        from unittest.mock import Mock, patch

        from buderus_wps.element_discovery import ElementDiscovery

        cache_file = tmp_path / "cache.json"
        self._write_cache(cache_file, reported_bytes=76279)
        adapter = Mock()
        adapter.send_frame.return_value = self._count_response(76279)
        discovery = ElementDiscovery(adapter)

        with patch.object(
            discovery, "discover", return_value=self._fresh()
        ) as full_discover:
            elements = discovery.discover_with_cache(
                str(cache_file), refresh=True, verify_size=True
            )

        full_discover.assert_called_once()
        assert [e.text for e in elements] == ["FRESH_PARAM"]
