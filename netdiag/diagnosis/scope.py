"""How far a problem reaches across the devices, and so where to look first.

One device that does not answer has a problem of its own. Several that do not,
while others do, point at what these share: a switch, a cable, a power supply.
The measurement already holds that comparison, so the report makes it instead
of leaving it to the user.

The way to a device starts at a NIC of this PC and may lead through a router.
An answer clears the part of the way it came along, and no other: a server that
answers over Wi-Fi says nothing about the cable to the line.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from ..core import Status
from ..i18n import Text, tr
from ..inventory import Device


class Seen(Enum):
    """What came back from one device."""

    OK = "ok"  # it answers every ping
    PRESENT = "present"  # it answers, but its loss is not known or is accepted
    LOSS = "loss"
    SILENT = "silent"  # no sign of life: no ping reply, no ARP, no TCP answer
    OTHER_SUBNET = "other_subnet"  # in no network of this PC, and not routed either
    LINK_DOWN = "link_down"  # this PC's NIC towards it has no link


ANSWERS = {Seen.OK, Seen.PRESENT, Seen.LOSS}

#: The problems in the order to look at, and the answers that clear the way of each.
_CLEARED_BY = {
    Seen.LINK_DOWN: set(),
    Seen.SILENT: ANSWERS,
    Seen.OTHER_SUBNET: ANSWERS,
    Seen.LOSS: {Seen.OK},
}


class Place(Enum):
    """Where to look first: the first part of the way that no answer clears."""

    THIS_PC = "this_pc"
    ROUTER = "router"
    SHARED = "shared"  # what the devices with the problem have in common
    DEVICE = "device"


_CHECK = {
    (Seen.LINK_DOWN, Place.THIS_PC): Text(
        "そのケーブルとスイッチのポート", "its cable and the switch port"
    ),
    (Seen.SILENT, Place.THIS_PC): Text(
        "このPCのケーブルとIP設定、共通のスイッチやルーター",
        "this PC's cable and IP settings, or the switch or router they all share",
    ),
    (Seen.SILENT, Place.ROUTER): Text(
        "このルーターとその先", "that router and what is behind it"
    ),
    (Seen.SILENT, Place.SHARED): Text(
        "共有するスイッチ・ケーブル・電源", "the switch, cabling or power they share"
    ),
    (Seen.SILENT, Place.DEVICE): Text(
        "この機器の電源・ケーブル・ポート", "its power, cable and switch port"
    ),
    (Seen.OTHER_SUBNET, Place.THIS_PC): Text(
        "このPCのIP設定とゲートウェイ", "this PC's IP settings and gateway"
    ),
    (Seen.OTHER_SUBNET, Place.ROUTER): Text(
        "ゲートウェイから先の経路か、このPCのIP設定",
        "the path past the gateway, or this PC's IP settings",
    ),
    (Seen.LOSS, Place.THIS_PC): Text(
        "このPCのケーブルとポート、共通のスイッチやルーター",
        "this PC's cable and port, or the switch or router they all share",
    ),
    (Seen.LOSS, Place.ROUTER): Text(
        "このルーターとその先", "that router and what is behind it"
    ),
    (Seen.LOSS, Place.SHARED): Text(
        "共有するスイッチ・ケーブル", "the switch or cabling they share"
    ),
    (Seen.LOSS, Place.DEVICE): Text(
        "この機器のケーブル・ポート", "its cable and switch port"
    ),
}


#: For devices in another subnet when a default gateway is set and nothing past
#: it answers: either this PC is set wrongly, or all that is behind it is off.
_NOTHING_PAST_GATEWAY = Text(
    "このPCのIP設定、ゲートウェイとその先の経路",
    "this PC's IP settings, the gateway and the path past it",
)


class Sighting(NamedTuple):
    """One device, what came back from it, and the way there."""

    device: Device
    seen: Optional[Seen]  # None: not measured, or it is this PC itself
    address: Optional[str] = None
    nic: Optional[str] = None  # this PC's, None if that is not certain
    router: Optional[str] = None
    unplugged: Sequence[str] = ()  # NICs that may lead there, but have no link


@dataclass(frozen=True)
class Scope:
    """One problem, the devices that have it, and where to look first."""

    problem: Seen
    place: Place
    having: List[Sighting]
    others: int  # devices on the same NIC without the problem
    listed: List[Sighting]  # every device of the check

    @property
    def status(self) -> Status:
        return Status.WARN if self.problem is Seen.LOSS else Status.FAIL

    @property
    def whole_groups(self) -> List[str]:
        """Groups of the device list that have the problem as a whole."""
        listed = Counter(s.device.group for s in self.listed)
        having = Counter(s.device.group for s in self.having)
        return [g for g, n in having.items() if g and n > 1 and n == listed[g]]

    @property
    def summary(self) -> str:
        """One line: what is wrong, what to check first, and who has it."""
        what, check = self._what(), self._check()
        named = len(self.having) == 1 and self.problem is not Seen.LINK_DOWN
        notes = [] if named else [self.who()]
        if self.place is not Place.THIS_PC:
            notes.append(self.witness())
        note = tr("。", "; ").join(notes)
        return tr(
            f"{what}。{check}を確認" + (f"（{note}）" if note else ""),
            f"{what}: check {check}" + (f" ({note})" if note else ""),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": f"devices.{self.problem.value}",
            "status": self.status.value,
            "place": self.place.value,
            "devices": [
                {"name": s.device.name, "host": s.device.host} for s in self.having
            ],
            "whole_groups": self.whole_groups,
            "others": self.others,
            "summary": self.summary,
        }

    # -- wording --------------------------------------------------------------

    def _check(self) -> str:
        first, check = self.having[0], _CHECK[self.problem, self.place]
        if self.problem is Seen.OTHER_SUBNET:
            if self.place is Place.THIS_PC and first.router:
                check = _NOTHING_PAST_GATEWAY
            if first.unplugged:
                return tr(
                    f"まずそのケーブル、次に{check}",
                    f"the cable there first, then {check}",
                )
        return str(check)

    def _what(self) -> str:
        n, first = len(self.having), self.having[0]
        name, nic = self._name(first), first.nic
        if self.problem is Seen.LINK_DOWN:
            return tr(f"このPCの {nic} がリンクダウン", f"this PC's {nic} has no link")
        if self.problem is Seen.OTHER_SUBNET:
            ja, en = f"{n}台", f"{n} devices are"
            if n == 1:
                ja, en = f"{name} ", f"{name} is"
            ja += "がこのPCと別のサブネット"
            en += " in another subnet than this PC"
            if first.unplugged:
                nics = ", ".join(first.unplugged)
                ja += f"で、{nics} はリンクダウン"
                en += f", and there is no link on {nics}"
            return tr(ja, en)
        silent = self.problem is Seen.SILENT
        ja, en = "", ""
        if self.place is Place.ROUTER:
            ja, en = f"{first.router} の先の", f" behind {first.router}"
        elif self.place is Place.THIS_PC and nic:
            ja, en = f"{nic} 側の", f" on {nic}"
        if n == 1:
            ja = f"{ja} {name}".lstrip()
            if silent:
                return tr(f"{ja} が応答なし", f"{name}{en} does not answer")
            return tr(f"{ja} にロス", f"{name}{en} loses packets")
        if self.place is Place.SHARED:
            if silent:
                return tr(f"{n}台が応答なし", f"{n} devices do not answer")
            return tr(f"{n}台にロス", f"{n} devices lose packets")
        if silent:
            return tr(
                f"{ja}{n}台がどれも応答なし", f"none of the {n} devices{en} answers"
            )
        return tr(
            f"{ja}応答する機器すべてにロス",
            f"every device{en} that answers ping loses packets",
        )

    def who(self) -> str:
        """The devices by group; a whole group goes without their names."""
        parts = []
        for group in dict.fromkeys(s.device.group for s in self.having):
            names = [self._name(s) for s in self.having if s.device.group == group]
            n, more = len(names), len(names) - _NAMES
            if group in self.whole_groups:
                parts.append(tr(f"{group} の全{n}台", f"all {n} of {group}"))
                continue
            listed = ", ".join(names[:_NAMES])
            if more > 0:
                listed += tr(f" ほか{more}台", f" and {more} more")
            parts.append(f"{group}: {listed}" if group else listed)
        return tr("、", "; ").join(parts)

    def witness(self) -> str:
        """Who shows that the way is good up to that place."""
        n, one = self.others, self.others <= 1
        ja, en = f"ほか{n}台は", f"{n} other{'' if one else 's'}"
        if not n:
            ja, en = "ゲートウェイは", "the gateway"
        if self.problem is Seen.LOSS:
            return tr(f"{ja}ロスなし", f"{en} {'loses' if one else 'lose'} none")
        return tr(f"{ja}応答", f"{en} {'answers' if one else 'answer'}")

    def _name(self, s: Sighting) -> str:
        """Its name, with the address if another device has the same name."""
        same = sum(1 for x in self.listed if x.device.name == s.device.name)
        return s.device.label if same > 1 else s.device.name


_NAMES = 5  # names written out per group


def scopes(
    sightings: Sequence[Sighting], gateway: Optional[Sighting] = None
) -> List[Scope]:
    """Every problem of the devices, one entry for each place to look at.

    *gateway* is what came back from this PC's default gateway. A lone device
    is left out while nothing else on its NIC answers: that does not tell
    whether the device or this PC's side is at fault.
    """
    listed = _one_per_address(sightings)
    found = []
    for problem, answers in _CLEARED_BY.items():
        fine = [s for s in listed if s.seen in answers]
        clearing = list(fine)
        if gateway is not None and gateway.seen in answers:
            clearing.append(gateway)
        places: Dict[Tuple[Any, ...], List[Sighting]] = {}
        for s in listed:
            if s.seen is problem:
                place = _place(s, clearing)
                router = None if place is Place.THIS_PC else s.router
                places.setdefault((place, s.nic, router), []).append(s)
        for (place, nic, _router), having in places.items():
            alone = len(having) == 1
            if place is Place.DEVICE and not alone:
                place = Place.SHARED
            if alone and place is Place.THIS_PC and problem in (Seen.SILENT, Seen.LOSS):
                continue
            others = sum(1 for s in fine if s.nic == nic)
            found.append(Scope(problem, place, having, others, listed))
    return found


def _place(s: Sighting, clearing: Sequence[Sighting]) -> Place:
    """The first part of the way to *s* that none of *clearing* came along."""
    same_nic = [c for c in clearing if c.nic == s.nic]
    past_router = s.router is not None and any(c.router == s.router for c in same_nic)
    if s.seen is Seen.OTHER_SUBNET:  # its IP settings can be wrong on a good NIC
        return Place.ROUTER if past_router else Place.THIS_PC
    if not same_nic:
        return Place.THIS_PC
    return Place.DEVICE if past_router or s.router is None else Place.ROUTER


def _one_per_address(sightings: Sequence[Sighting]) -> List[Sighting]:
    """A device listed in several rows, with other ports in each, is one device.

    It is there if one of the rows shows it.
    """
    found: Dict[str, Sighting] = {}
    for s in sightings:
        key = s.address or s.device.host
        if key not in found or (found[key].seen not in ANSWERS and s.seen in ANSWERS):
            found[key] = s
    return list(found.values())
