"""Tolerant parsers for the stable, machine-relevant parts of ``v4l2-ctl``.

``v4l2-ctl`` output is intended for people rather than as a versioned data
format.  These parsers consequently key off the command's labels and
indentation, ignore unknown sections, and retain interval/size ranges instead
of inventing discrete modes.

The models are deliberately local to this module.  This keeps Linux discovery
usable while the application's wider report schema evolves.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from fractions import Fraction
from typing import TypeAlias

ControlValue: TypeAlias = int | str

_DEVICE_PATH = re.compile(r"^\s*(?P<path>/dev/\S+)\s*$")
_FORMAT = re.compile(
    r"^\s*\[(?P<index>\d+)]\s*:\s*'(?P<fourcc>[^']+)'\s*"
    r"(?:\((?P<details>.*)\))?\s*$"
)
_TYPE = re.compile(r"^\s*Type\s*:\s*(?P<type>.+?)\s*$", re.IGNORECASE)
_DISCRETE_SIZE = re.compile(
    r"^\s*Size\s*:\s*Discrete\s+" r"(?P<width>\d+)x(?P<height>\d+)\s*$",
    re.IGNORECASE,
)
_RANGED_SIZE = re.compile(
    r"^\s*Size\s*:\s*(?P<kind>Stepwise|Continuous)\s+"
    r"(?P<min_width>\d+)x(?P<min_height>\d+)\s*-\s*"
    r"(?P<max_width>\d+)x(?P<max_height>\d+)"
    r"(?:\s+with\s+step\s+(?P<step_width>\d+)/(?P<step_height>\d+))?\s*$",
    re.IGNORECASE,
)
_NUMBER = r"(?:\d+(?:\.\d*)?|\.\d+)"
_DISCRETE_INTERVAL = re.compile(
    rf"^\s*Interval\s*:\s*Discrete\s+(?P<seconds>{_NUMBER})s"
    rf"(?:\s+\((?P<fps>{_NUMBER})\s+fps\))?\s*$",
    re.IGNORECASE,
)
_RANGED_INTERVAL = re.compile(
    rf"^\s*Interval\s*:\s*(?P<kind>Stepwise|Continuous)\s+"
    rf"(?P<minimum>{_NUMBER})s\s*-\s*(?P<maximum>{_NUMBER})s"
    rf"(?:\s+with\s+step\s+(?P<step>{_NUMBER})s)?\s*$",
    re.IGNORECASE,
)
_CONTROL = re.compile(
    r"^\s*(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s+"
    r"(?P<id>0x[0-9A-Fa-f]+)\s+"
    r"\((?P<type>[^)]+)\)\s*:\s*(?P<attributes>.*)$"
)
_MENU_ENTRY = re.compile(
    r"^\s+(?P<value>-?(?:0x[0-9A-Fa-f]+|\d+))\s*:\s*(?P<label>.+?)\s*$"
)
_ATTRIBUTE = re.compile(r"(?<!\S)(?P<key>min|max|step|default|value|flags)=")
_INTEGER = re.compile(r"^-?(?:0x[0-9A-Fa-f]+|\d+)$")
_VALUE_LABEL = re.compile(
    r"^(?P<value>-?(?:0x[0-9A-Fa-f]+|\d+))\s+\((?P<label>.*)\)$"
)
_QUERYCAP_FIELD = re.compile(r"^\s+(?P<key>[^:]+?)\s*:\s*(?P<value>.*?)\s*$")


@dataclass(frozen=True, slots=True)
class V4L2Rational:
    """An exact rational parsed from a decimal printed by ``v4l2-ctl``."""

    numerator: int
    denominator: int = 1

    def __post_init__(self) -> None:
        if self.denominator == 0:
            raise ValueError("denominator must not be zero")
        normalized = Fraction(self.numerator, self.denominator)
        object.__setattr__(self, "numerator", normalized.numerator)
        object.__setattr__(self, "denominator", normalized.denominator)

    @classmethod
    def from_decimal(cls, value: str) -> V4L2Rational:
        """Create an exact rational from a decimal string."""
        fraction = Fraction(value)
        return cls(fraction.numerator, fraction.denominator)

    def __float__(self) -> float:
        return self.numerator / self.denominator

    def to_dict(self) -> dict[str, int]:
        """Return this rational as a JSON-compatible mapping."""
        return {"numerator": self.numerator, "denominator": self.denominator}


@dataclass(frozen=True, slots=True)
class V4L2DeviceGroup:
    """One physical/logical device group from ``v4l2-ctl --list-devices``."""

    name: str
    bus_info: str | None
    nodes: tuple[str, ...]

    @property
    def video_nodes(self) -> tuple[str, ...]:
        """The video-device nodes in this group."""
        return tuple(
            node for node in self.nodes if node.startswith("/dev/video")
        )

    @property
    def media_nodes(self) -> tuple[str, ...]:
        """The media-controller nodes in this group."""
        return tuple(
            node for node in self.nodes if node.startswith("/dev/media")
        )

    def to_dict(self) -> dict[str, object]:
        """Return this device group as a JSON-compatible mapping."""
        return {
            "name": self.name,
            "bus_info": self.bus_info,
            "nodes": list(self.nodes),
            "video_nodes": list(self.video_nodes),
            "media_nodes": list(self.media_nodes),
        }


@dataclass(frozen=True, slots=True)
class V4L2FrameInterval:
    """A discrete frame interval or an unexpanded interval constraint."""

    kind: str
    seconds: V4L2Rational | None = None
    fps: V4L2Rational | None = None
    minimum_seconds: V4L2Rational | None = None
    maximum_seconds: V4L2Rational | None = None
    step_seconds: V4L2Rational | None = None

    def to_dict(self) -> dict[str, object]:
        """Return this frame interval as a JSON-compatible mapping."""
        result: dict[str, object] = {"kind": self.kind}
        if self.seconds is not None:
            result["seconds"] = self.seconds.to_dict()
        if self.fps is not None:
            result["fps"] = self.fps.to_dict()
        if self.minimum_seconds is not None:
            result["minimum_seconds"] = self.minimum_seconds.to_dict()
        if self.maximum_seconds is not None:
            result["maximum_seconds"] = self.maximum_seconds.to_dict()
        if self.step_seconds is not None:
            result["step_seconds"] = self.step_seconds.to_dict()
        return result


@dataclass(frozen=True, slots=True)
class V4L2FrameSize:
    """A discrete frame size or an unexpanded size constraint."""

    kind: str
    width: int | None = None
    height: int | None = None
    minimum_width: int | None = None
    minimum_height: int | None = None
    maximum_width: int | None = None
    maximum_height: int | None = None
    step_width: int | None = None
    step_height: int | None = None
    intervals: tuple[V4L2FrameInterval, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Return this frame size as a JSON-compatible mapping."""
        result: dict[str, object] = {
            "kind": self.kind,
            "intervals": [interval.to_dict() for interval in self.intervals],
        }
        for key in (
            "width",
            "height",
            "minimum_width",
            "minimum_height",
            "maximum_width",
            "maximum_height",
            "step_width",
            "step_height",
        ):
            value = getattr(self, key)
            if value is not None:
                result[key] = value
        return result


@dataclass(frozen=True, slots=True)
class V4L2PixelFormat:
    """One native or emulated pixel format and its valid size constraints."""

    index: int
    fourcc: str
    description: str | None
    flags: tuple[str, ...]
    sizes: tuple[V4L2FrameSize, ...]

    @property
    def compressed(self) -> bool:
        """Whether the driver marks this pixel format as compressed."""
        return any(flag.casefold() == "compressed" for flag in self.flags)

    @property
    def emulated(self) -> bool:
        """Whether the driver marks this pixel format as emulated."""
        return any(flag.casefold() == "emulated" for flag in self.flags)

    def to_dict(self) -> dict[str, object]:
        """Return this pixel format as a JSON-compatible mapping."""
        return {
            "index": self.index,
            "fourcc": self.fourcc,
            "description": self.description,
            "flags": list(self.flags),
            "compressed": self.compressed,
            "emulated": self.emulated,
            "sizes": [size.to_dict() for size in self.sizes],
        }


@dataclass(frozen=True, slots=True)
class V4L2FormatListing:
    """Parsed result of one ``--list-formats-ext`` invocation."""

    buffer_type: str | None
    formats: tuple[V4L2PixelFormat, ...]

    def to_dict(self) -> dict[str, object]:
        """Return this format listing as a JSON-compatible mapping."""
        return {
            "buffer_type": self.buffer_type,
            "formats": [
                pixel_format.to_dict() for pixel_format in self.formats
            ],
        }


@dataclass(frozen=True, slots=True)
class V4L2MenuEntry:
    """One explicit value/label pair belonging to a menu control."""

    value: int
    label: str

    def to_dict(self) -> dict[str, object]:
        """Return this menu entry as a JSON-compatible mapping."""
        return {"value": self.value, "label": self.label}


@dataclass(frozen=True, slots=True)
class V4L2Control:
    """One control from ``v4l2-ctl --list-ctrls-menus``."""

    name: str
    control_id: str
    control_type: str
    minimum: ControlValue | None = None
    maximum: ControlValue | None = None
    step: ControlValue | None = None
    default: ControlValue | None = None
    value: ControlValue | None = None
    value_label: str | None = None
    flags: tuple[str, ...] = ()
    menu_entries: tuple[V4L2MenuEntry, ...] = ()

    @property
    def numeric_id(self) -> int:
        """The hexadecimal control identifier converted to an integer."""
        return int(self.control_id, 16)

    def to_dict(self) -> dict[str, object]:
        """Return this control as a JSON-compatible mapping."""
        return {
            "name": self.name,
            "id": self.control_id,
            "type": self.control_type,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "step": self.step,
            "default": self.default,
            "value": self.value,
            "value_label": self.value_label,
            "flags": list(self.flags),
            "menu_entries": [entry.to_dict() for entry in self.menu_entries],
        }


@dataclass(frozen=True, slots=True)
class V4L2DeviceMetadata:
    """Querycap identity and effective node capabilities.

    ``Device Caps`` is authoritative when present.  This is essential for UVC
    devices whose aggregate ``Capabilities`` mention both video and metadata
    while the selected ``/dev/videoN`` node exposes only one of them.
    """

    driver_name: str | None
    card_type: str | None
    bus_info: str | None
    driver_version: str | None
    capabilities_mask: int | None
    capabilities: tuple[str, ...]
    device_caps_mask: int | None
    device_capabilities: tuple[str, ...]

    @property
    def effective_capabilities(self) -> tuple[str, ...]:
        """The device-specific capabilities, falling back to global ones."""
        if self.device_caps_mask is not None or self.device_capabilities:
            return self.device_capabilities
        return self.capabilities

    @property
    def is_video_capture_node(self) -> bool:
        """Whether this node exposes a supported video-capture capability."""
        names = {name.casefold() for name in self.effective_capabilities}
        return bool(
            names
            & {
                "video capture",
                "video capture multiplanar",
                "video capture multi-planar",
            }
        )

    @property
    def is_metadata_capture_node(self) -> bool:
        """Whether this node exposes metadata capture."""
        return "metadata capture" in {
            name.casefold() for name in self.effective_capabilities
        }

    @property
    def supports_streaming(self) -> bool:
        """Whether this node advertises streaming I/O."""
        return "streaming" in {
            name.casefold() for name in self.effective_capabilities
        }

    @property
    def node_kind(self) -> str:
        """A stable classification derived from effective capabilities."""
        if self.is_video_capture_node and self.is_metadata_capture_node:
            return "video_and_metadata_capture"
        if self.is_video_capture_node:
            return "video_capture"
        if self.is_metadata_capture_node:
            return "metadata_capture"
        return "non_capture"

    def to_dict(self) -> dict[str, object]:
        """Return this device metadata as a JSON-compatible mapping."""
        return {
            "driver_name": self.driver_name,
            "card_type": self.card_type,
            "bus_info": self.bus_info,
            "driver_version": self.driver_version,
            "capabilities_mask": self.capabilities_mask,
            "capabilities": list(self.capabilities),
            "device_caps_mask": self.device_caps_mask,
            "device_capabilities": list(self.device_capabilities),
            "effective_capabilities": list(self.effective_capabilities),
            "is_video_capture_node": self.is_video_capture_node,
            "is_metadata_capture_node": self.is_metadata_capture_node,
            "supports_streaming": self.supports_streaming,
            "node_kind": self.node_kind,
        }


@dataclass(slots=True)
class _SizeBuilder:
    kind: str
    width: int | None = None
    height: int | None = None
    minimum_width: int | None = None
    minimum_height: int | None = None
    maximum_width: int | None = None
    maximum_height: int | None = None
    step_width: int | None = None
    step_height: int | None = None
    intervals: list[V4L2FrameInterval] | None = None

    def finish(self) -> V4L2FrameSize:
        return V4L2FrameSize(
            kind=self.kind,
            width=self.width,
            height=self.height,
            minimum_width=self.minimum_width,
            minimum_height=self.minimum_height,
            maximum_width=self.maximum_width,
            maximum_height=self.maximum_height,
            step_width=self.step_width,
            step_height=self.step_height,
            intervals=tuple(self.intervals or ()),
        )


@dataclass(slots=True)
class _FormatBuilder:
    index: int
    fourcc: str
    description: str | None
    flags: tuple[str, ...]
    sizes: list[V4L2FrameSize]

    def finish(self) -> V4L2PixelFormat:
        return V4L2PixelFormat(
            index=self.index,
            fourcc=self.fourcc,
            description=self.description,
            flags=self.flags,
            sizes=tuple(self.sizes),
        )


@dataclass(slots=True)
class _ControlBuilder:
    name: str
    control_id: str
    control_type: str
    minimum: ControlValue | None
    maximum: ControlValue | None
    step: ControlValue | None
    default: ControlValue | None
    value: ControlValue | None
    value_label: str | None
    flags: tuple[str, ...]
    menu_entries: list[V4L2MenuEntry]

    def finish(self) -> V4L2Control:
        return V4L2Control(
            name=self.name,
            control_id=self.control_id,
            control_type=self.control_type,
            minimum=self.minimum,
            maximum=self.maximum,
            step=self.step,
            default=self.default,
            value=self.value,
            value_label=self.value_label,
            flags=self.flags,
            menu_entries=tuple(self.menu_entries),
        )


def parse_list_devices(output: str) -> tuple[V4L2DeviceGroup, ...]:
    """Parse ``v4l2-ctl --list-devices`` without guessing node capabilities."""
    groups: list[V4L2DeviceGroup] = []
    current_name: str | None = None
    current_bus: str | None = None
    current_nodes: list[str] = []

    def finish_group() -> None:
        nonlocal current_name, current_bus, current_nodes
        if current_name is not None:
            groups.append(
                V4L2DeviceGroup(current_name, current_bus, tuple(current_nodes))
            )
        current_name = None
        current_bus = None
        current_nodes = []

    for line in output.splitlines():
        path_match = _DEVICE_PATH.match(line)
        if path_match:
            if current_name is not None:
                current_nodes.append(path_match.group("path"))
            continue

        stripped = line.strip()
        if not stripped or not stripped.endswith(":") or line[:1].isspace():
            continue

        finish_group()
        heading = stripped[:-1].rstrip()
        current_name, current_bus = _split_device_heading(heading)

    finish_group()
    return tuple(groups)


def parse_list_formats_ext(output: str) -> V4L2FormatListing:
    """Parse ``--list-formats-ext`` while retaining stepwise/continuous ranges."""
    buffer_type: str | None = None
    formats: list[V4L2PixelFormat] = []
    current_format: _FormatBuilder | None = None
    current_size: _SizeBuilder | None = None

    def finish_size() -> None:
        nonlocal current_size
        if current_format is not None and current_size is not None:
            current_format.sizes.append(current_size.finish())
        current_size = None

    def finish_format() -> None:
        nonlocal current_format
        finish_size()
        if current_format is not None:
            formats.append(current_format.finish())
        current_format = None

    for line in output.splitlines():
        type_match = _TYPE.match(line)
        if type_match and buffer_type is None:
            buffer_type = type_match.group("type").strip()
            continue

        format_match = _FORMAT.match(line)
        if format_match:
            finish_format()
            description, flags = _parse_format_details(
                format_match.group("details")
            )
            current_format = _FormatBuilder(
                index=int(format_match.group("index")),
                fourcc=format_match.group("fourcc"),
                description=description,
                flags=flags,
                sizes=[],
            )
            continue

        size_match = _DISCRETE_SIZE.match(line)
        if size_match and current_format is not None:
            finish_size()
            current_size = _SizeBuilder(
                kind="discrete",
                width=int(size_match.group("width")),
                height=int(size_match.group("height")),
                intervals=[],
            )
            continue

        ranged_size_match = _RANGED_SIZE.match(line)
        if ranged_size_match and current_format is not None:
            finish_size()
            current_size = _SizeBuilder(
                kind=ranged_size_match.group("kind").casefold(),
                minimum_width=int(ranged_size_match.group("min_width")),
                minimum_height=int(ranged_size_match.group("min_height")),
                maximum_width=int(ranged_size_match.group("max_width")),
                maximum_height=int(ranged_size_match.group("max_height")),
                step_width=_optional_int(ranged_size_match.group("step_width")),
                step_height=_optional_int(
                    ranged_size_match.group("step_height")
                ),
                intervals=[],
            )
            continue

        interval_match = _DISCRETE_INTERVAL.match(line)
        if interval_match and current_size is not None:
            assert current_size.intervals is not None
            current_size.intervals.append(
                V4L2FrameInterval(
                    kind="discrete",
                    seconds=V4L2Rational.from_decimal(
                        interval_match.group("seconds")
                    ),
                    fps=(
                        V4L2Rational.from_decimal(interval_match.group("fps"))
                        if interval_match.group("fps") is not None
                        else None
                    ),
                )
            )
            continue

        ranged_interval_match = _RANGED_INTERVAL.match(line)
        if ranged_interval_match and current_size is not None:
            assert current_size.intervals is not None
            current_size.intervals.append(
                V4L2FrameInterval(
                    kind=ranged_interval_match.group("kind").casefold(),
                    minimum_seconds=V4L2Rational.from_decimal(
                        ranged_interval_match.group("minimum")
                    ),
                    maximum_seconds=V4L2Rational.from_decimal(
                        ranged_interval_match.group("maximum")
                    ),
                    step_seconds=(
                        V4L2Rational.from_decimal(
                            ranged_interval_match.group("step")
                        )
                        if ranged_interval_match.group("step") is not None
                        else None
                    ),
                )
            )

    finish_format()
    return V4L2FormatListing(buffer_type=buffer_type, formats=tuple(formats))


def parse_list_ctrls_menus(output: str) -> tuple[V4L2Control, ...]:
    """Parse controls, including menu labels and signed numeric attributes."""
    controls: list[V4L2Control] = []
    current: _ControlBuilder | None = None

    def finish_control() -> None:
        nonlocal current
        if current is not None:
            controls.append(current.finish())
        current = None

    for line in output.splitlines():
        control_match = _CONTROL.match(line)
        if control_match:
            finish_control()
            attributes, flags, value_label = _parse_control_attributes(
                control_match.group("attributes")
            )
            current = _ControlBuilder(
                name=control_match.group("name"),
                control_id=control_match.group("id").lower(),
                control_type=control_match.group("type").strip(),
                minimum=attributes.get("min"),
                maximum=attributes.get("max"),
                step=attributes.get("step"),
                default=attributes.get("default"),
                value=attributes.get("value"),
                value_label=value_label,
                flags=flags,
                menu_entries=[],
            )
            continue

        menu_match = _MENU_ENTRY.match(line)
        if menu_match and current is not None:
            current.menu_entries.append(
                V4L2MenuEntry(
                    value=_parse_integer(menu_match.group("value")),
                    label=menu_match.group("label").strip(),
                )
            )

    finish_control()
    return tuple(controls)


def parse_querycap(output: str) -> V4L2DeviceMetadata:
    """Parse the ``Driver Info`` querycap block from ``--all`` or ``-D``."""
    fields: dict[str, str] = {}
    capabilities: list[str] = []
    device_capabilities: list[str] = []
    capability_target: list[str] | None = None
    in_driver_info = False

    for line in output.splitlines():
        stripped = line.strip()
        if stripped == "Driver Info:":
            in_driver_info = True
            capability_target = None
            continue
        if not in_driver_info:
            continue
        if stripped and not line[:1].isspace():
            break

        field_match = _QUERYCAP_FIELD.match(line)
        if field_match:
            key = " ".join(field_match.group("key").split())
            value = field_match.group("value").strip()
            fields[key] = value
            if key == "Capabilities":
                capability_target = capabilities
            elif key == "Device Caps":
                capability_target = device_capabilities
            else:
                capability_target = None
            continue

        if stripped and capability_target is not None:
            capability_target.append(stripped)

    return V4L2DeviceMetadata(
        driver_name=fields.get("Driver name"),
        card_type=fields.get("Card type"),
        bus_info=fields.get("Bus info"),
        driver_version=fields.get("Driver version"),
        capabilities_mask=_parse_mask(fields.get("Capabilities")),
        capabilities=tuple(capabilities),
        device_caps_mask=_parse_mask(fields.get("Device Caps")),
        device_capabilities=tuple(device_capabilities),
    )


def parse_all_metadata(output: str) -> V4L2DeviceMetadata:
    """Alias with a command-oriented name for metadata extracted from ``--all``."""
    return parse_querycap(output)


def _split_device_heading(heading: str) -> tuple[str, str | None]:
    if heading.endswith(")") and " (" in heading:
        name, separator, possible_bus = heading.rpartition(" (")
        if separator and name.strip() and possible_bus[:-1].strip():
            return name.strip(), possible_bus[:-1].strip()
    return heading, None


def _parse_format_details(
    details: str | None,
) -> tuple[str | None, tuple[str, ...]]:
    if details is None:
        return None, ()
    parts = [part.strip() for part in details.split(",")]
    description = parts[0] or None
    flags = tuple(part for part in parts[1:] if part)
    return description, flags


def _parse_control_attributes(
    text: str,
) -> tuple[dict[str, ControlValue], tuple[str, ...], str | None]:
    matches = list(_ATTRIBUTE.finditer(text))
    values: dict[str, ControlValue] = {}
    flags: tuple[str, ...] = ()
    value_label: str | None = None

    for index, match in enumerate(matches):
        end = (
            matches[index + 1].start()
            if index + 1 < len(matches)
            else len(text)
        )
        raw_value = text[match.end() : end].strip().rstrip(",").strip()
        key = match.group("key")
        if key == "flags":
            flags = tuple(
                flag.strip() for flag in raw_value.split(",") if flag.strip()
            )
            continue
        if key == "value":
            label_match = _VALUE_LABEL.match(raw_value)
            if label_match:
                raw_value = label_match.group("value")
                value_label = label_match.group("label").strip() or None
        values[key] = _parse_control_value(raw_value)

    return values, flags, value_label


def _parse_control_value(value: str) -> ControlValue:
    if _INTEGER.fullmatch(value):
        return _parse_integer(value)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def _parse_integer(value: str) -> int:
    sign = -1 if value.startswith("-") else 1
    unsigned = value[1:] if sign < 0 else value
    return sign * int(unsigned, 16 if unsigned.lower().startswith("0x") else 10)


def _parse_mask(value: str | None) -> int | None:
    if value is None or not _INTEGER.fullmatch(value):
        return None
    return _parse_integer(value)


def _optional_int(value: str | None) -> int | None:
    return int(value) if value is not None else None


# Long aliases make call sites self-documenting when more platform parsers are
# imported into the same module.
parse_v4l2_list_devices = parse_list_devices
parse_v4l2_list_formats_ext = parse_list_formats_ext
parse_v4l2_list_ctrls_menus = parse_list_ctrls_menus
parse_v4l2_querycap = parse_querycap
