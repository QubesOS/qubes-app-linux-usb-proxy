#!/usr/bin/python3 -O
# vim: fileencoding=utf-8
#
# The Qubes OS Project, https://www.qubes-os.org/
#
# Copyright (C) 2016  Marek Marczykowski-Górecki
#                                   <marmarek@invisiblethingslab.com>
# Copyright (C) 2024  Piotr Bartman-Szwarc
#                                   <prbartman@invisiblethingslab.com>
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along
# with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.
import asyncio
import collections
import dataclasses
import fcntl
import grp
import os
import re
import string
import subprocess
import sys

import tempfile
from typing import List, Optional, Dict, Tuple, Any

import qubes.exc
from qubes.utils import sanitize_stderr_for_log

try:
    from qubes.device_protocol import DeviceInfo
    from qubes.device_protocol import DeviceInterface
    from qubes.device_protocol import Port
    from qubes.ext import utils

    def get_assigned_devices(devices):
        yield from devices.get_assigned_devices()

except ImportError:
    # This extension supports both the legacy and new device API.
    # In the case of the legacy backend, functionality is limited.
    from qubes.devices import DeviceInfo as LegacyDeviceInfo
    from qubesusbproxy import utils

    class DescriptionOverrider:
        # pylint: disable=too-few-public-methods
        @property
        def description(self):
            return self.name

    class DeviceInfo(DescriptionOverrider, LegacyDeviceInfo):  # type: ignore
        def __init__(self, port):
            # not supported options in legacy code
            self.safe_chars = self.safe_chars.replace(" ", "")
            super().__init__(port.backend_domain, port.port_id)

            # needed but not in legacy DeviceInfo
            self._vendor = None
            self._product = None
            self._manufacturer = None
            self._name = None
            self._serial = None
            # `_load_interfaces_from_qubesdb` will never be called
            self._interfaces = "?******"
            self._busy = None

        @property
        def frontend_domain(self):
            return self.attachment

    @dataclasses.dataclass
    class Port:  # type: ignore
        backend_domain: Any
        port_id: Any
        devclass: Any

    class DeviceInterface:  # type: ignore
        # pylint: disable=too-few-public-methods
        pass

    def get_assigned_devices(devices):
        yield from devices.assignments(persistent=True)


try:
    from qubes.device_protocol import AssignmentMode

except ImportError:
    # Kept separate from the block above on purpose: a core-admin that knows
    # about the new device API but not about assignment modes should not
    # be downgraded to the legacy API.
    AssignmentMode = None


try:
    from qubes.devices import qbool_untrusted_used

except ImportError:
    # Kept separate from the block above on purpose: a core-admin that knows
    # about the new device API but not yet about usage tracking shouldn't
    # fall back to the legacy API.

    def qbool_untrusted_used(untrusted_used, log=None) -> bool:
        # pylint: disable=unused-argument
        # legacy fallback: absent or a false literal means free, anything
        # else busy (the backend writes "False" once a device is released)
        if untrusted_used is None:
            return False
        if isinstance(untrusted_used, bytes):
            untrusted_used = untrusted_used.decode("ascii", errors="replace")
        return untrusted_used.strip().lower() not in ("0", "no", "false", "off")


def backend_busy_ports(backend_domain, *args, **kwargs):
    """`DeviceManager.busy_ports`, empty on a core-admin without it."""
    method = getattr(backend_domain.devices, "busy_ports", None)
    if method is None:
        return {}
    return method(*args, **kwargs)


try:
    from qubes.devices import untracked_local_usage

except ImportError:

    def untracked_local_usage(backend):
        # pylint: disable=unused-argument
        # legacy fallback
        return {"block"}


def untracked_subdevices(device):
    """
    Subdevices of *device* that can be used inside its backend qube, while
    the backend does not report that usage.
    """
    untracked = untracked_local_usage(device.backend_domain)
    if not untracked:
        # no need to enumerate the subdevices
        return []
    return [
        sub
        for sub in getattr(device, "subdevices", [])
        if sub.port.devclass in untracked
    ]


def find_attached_subdevice(device):
    """`Attachments.attached_subdevice`, `None` without it."""
    attachments = getattr(device.backend_domain.devices, "attachments", None)
    if attachments is None:
        return None
    return attachments().attached_subdevice(device)


import qubes.devices
import qubes.ext
import qubes.vm.adminvm

usb_device_re = re.compile(r"^[0-9]+-[0-9]+(_[0-9]+)*$")
# should match valid VM name
usb_connected_to_re = re.compile(rb"^[a-zA-Z][a-zA-Z0-9_.-]*$")
usb_device_hw_ident_re = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{4} ")

HWDATA_PATH = "/usr/share/hwdata"


class USBDevice(DeviceInfo):
    _usb_known_devices = None
    _busy: Optional[bool]
    FORCE_SUPPORTED = True
    PARENT_CLASSES = ()

    # pylint: disable=too-few-public-methods
    def __init__(
        self,
        port: qubes.device_protocol.Port,
        exported: Optional[bool] = None,
    ):
        if port.devclass != "usb":
            raise qubes.exc.QubesValueError(
                f"Incompatible device class for input port: {port.devclass}"
            )

        # the superclass can restrict the allowed characters
        self.safe_chars = (
            string.ascii_letters + string.digits + string.punctuation + " "
        )

        # init parent class
        super().__init__(port)

        self._qdb_ident = port.port_id.replace(".", "_")
        self._qdb_path = "/qubes-usb-devices/" + self._qdb_ident
        self._vendor_id: Optional[str] = None
        self._product_id: Optional[str] = None
        # optimization: when listing, we calculate it once and pass it here to
        #  avoid lazy evaluation later for each device.
        #  bus = exported OR used
        self._exported = exported

    @property
    def vendor(self) -> str:
        """
        Device vendor from local database `/usr/share/hwdata/usb.ids`

        Could be empty string or "unknown".

        Lazy loaded.
        """
        if self._vendor is None:
            result = self._load_desc_from_qubesdb()["vendor"]
        else:
            result = self._vendor
        return result

    @property
    def product(self) -> str:
        """
        Device name from local database `/usr/share/hwdata/usb.ids`

        Could be empty string or "unknown".

        Lazy loaded.
        """
        if self._product is None:
            result = self._load_desc_from_qubesdb()["product"]
        else:
            result = self._product
        return result

    @property
    def manufacturer(self) -> str:
        """
        The name of the manufacturer of the device introduced by device itself

        Could be empty string or "unknown".

        Lazy loaded.
        """
        if self._manufacturer is None:
            result = self._load_desc_from_qubesdb()["manufacturer"]
        else:
            result = self._manufacturer
        return result

    @property
    def name(self) -> str:
        """
        The name of the device it introduced itself with (could be empty string)

        Could be empty string or "unknown".

        Lazy loaded.
        """
        if self._name is None:
            result = self._load_desc_from_qubesdb()["name"]
        else:
            result = self._name
        return result

    @property
    def serial(self) -> str:
        """
        The serial number of the device it introduced itself with.

        Could be empty string or "unknown".

        Lazy loaded.
        """
        if self._serial is None:
            result = self._load_desc_from_qubesdb()["serial"]
        else:
            result = self._serial
        return result

    @property
    def interfaces(self) -> List[DeviceInterface]:
        """
        List of device interfaces.

        Every device should have at least one interface.
        """
        if self._interfaces is None:
            result = self._load_interfaces_from_qubesdb()
        else:
            result = self._interfaces
        return result

    @property
    def parent_device(self) -> Optional[DeviceInfo]:
        """
        The parent device, if any.

        A USB device has no parents.
        """
        return None

    def _load_interfaces_from_qubesdb(self) -> List[DeviceInterface]:
        result = [DeviceInterface.unknown()]
        if not self.backend_domain.is_running():
            # don't cache this value
            return result
        untrusted_interfaces: bytes = self.backend_domain.untrusted_qdb.read(
            self._qdb_path + "/interfaces"
        )
        if not untrusted_interfaces:
            return result
        self._interfaces = result = [
            DeviceInterface(
                self._sanitize(ifc, safe_chars=string.hexdigits), devclass="usb"
            )
            for ifc in untrusted_interfaces.split(b":")
            if ifc
        ]
        return result

    def _load_desc_from_qubesdb(self) -> Dict[str, str]:
        unknown = "unknown"
        result = {
            "vendor": unknown,
            "vendor ID": "0000",
            "product": unknown,
            "product ID": "0000",
            "manufacturer": unknown,
            "name": unknown,
            "serial": unknown,
        }
        if not self.backend_domain.is_running():
            # don't cache this value
            return result
        untrusted_device_desc: bytes = self.backend_domain.untrusted_qdb.read(
            self._qdb_path + "/desc"
        )
        if not untrusted_device_desc:
            return result
        try:
            (
                untrusted_vend_prod_id,
                untrusted_manufacturer,
                untrusted_name,
                untrusted_serial,
            ) = untrusted_device_desc.split(b" ")
            untrusted_vendor_id, untrusted_product_id = (
                untrusted_vend_prod_id.split(b":")
            )
        except ValueError:
            # desc doesn't contain correctly formatted data,
            # but it is not empty. We cannot parse it,
            # but we can still put it to the `name` just to provide
            # some information to the user.
            untrusted_vendor_id, untrusted_product_id = (b"0000", b"0000")
            (untrusted_manufacturer, untrusted_serial) = (
                unknown.encode() for _ in range(2)
            )
            untrusted_name = untrusted_device_desc.replace(b" ", b"_")

        # Data successfully loaded, cache these values
        self._vendor_id = result["vendor ID"] = self._sanitize(
            untrusted_vendor_id
        )
        self._product_id = result["product ID"] = self._sanitize(
            untrusted_product_id
        )
        vendor, product = self._get_vendor_and_product_names(
            self._vendor_id, self._product_id
        )
        self._vendor = result["vendor"] = self._sanitize(vendor.encode())
        self._product = result["product"] = self._sanitize(product.encode())
        self._manufacturer = result["manufacturer"] = self._sanitize(
            untrusted_manufacturer
        )
        self._name = result["name"] = self._sanitize(untrusted_name)
        self._name = result["serial"] = self._sanitize(untrusted_serial)
        return result

    def _sanitize(
        self, untrusted_device_desc: bytes, safe_chars: Optional[str] = None
    ) -> str:
        # rb'USB\x202.0\x20Camera' -> 'USB 2.0 Camera'
        if safe_chars is None:
            safe_chars = self.safe_chars
        safe_chars_set = set(safe_chars)

        result = ""
        i = 0
        while i < len(untrusted_device_desc):
            c = chr(untrusted_device_desc[i])
            if c == "\\":
                i += 1
                if i >= len(untrusted_device_desc):
                    break
                c = chr(untrusted_device_desc[i])
                if c == "x":
                    i += 2
                    if i >= len(untrusted_device_desc):
                        break
                    hex_code = untrusted_device_desc[i - 1 : i + 1]
                    try:
                        for j in range(2):
                            if hex_code[j] not in b"0123456789abcdefABCDEF":
                                raise ValueError()
                        hex_value = int(hex_code, 16)
                        c = chr(hex_value)
                    except ValueError:
                        c = "_"

            if c in safe_chars_set:
                result += c
            else:
                result += "_"
            i += 1
        return result

    @property
    def attachment(self):
        if not self.backend_domain.is_running():
            return None
        untrusted_connected_to = self.backend_domain.untrusted_qdb.read(
            self._qdb_path + "/connected-to"
        )
        if not untrusted_connected_to:
            return None
        if not usb_connected_to_re.match(untrusted_connected_to):
            self.backend_domain.log.warning(
                f"Device {self.port_id} has invalid chars in connected-to "
                "property"
            )
            return None
        untrusted_connected_to = untrusted_connected_to.decode(
            "ascii", errors="strict"
        )
        try:
            connected_to = self.backend_domain.app.domains[
                untrusted_connected_to
            ]
        except KeyError:
            self.backend_domain.log.warning(
                f"Device {self.port_id} has invalid VM name in connected-to "
                f"property: {untrusted_connected_to}"
            )
            return None
        return connected_to

    @property
    def busy(self) -> bool:
        """
        Is this device busy?  A device is considered busy if it or any of
        its children is in use: attached to a VM or used locally in the
        backend VM (mounted or part of a device-mapper).
        """
        if self._busy is None:
            if not self.backend_domain.is_running():
                # don't cache this value
                return False

            exported = self._exported
            if exported is None:
                # expensive
                busy_ports = backend_busy_ports(self.backend_domain)
                exported = self.port_id in busy_ports.get("usb", ())
            if exported:
                self._busy = True
                return self._busy

            untrusted_busy = self.backend_domain.untrusted_qdb.read(
                self._qdb_path + "/used"
            )
            # A missing marker for USB simply means "not used".
            self._busy = qbool_untrusted_used(
                untrusted_busy, self.backend_domain.log
            )
        return self._busy

    @property
    def device_id(self) -> str:
        """
        Get identification of a device not related to port.
        """
        if self._vendor_id is None:
            vendor_id = self._load_desc_from_qubesdb()["vendor ID"]
        else:
            vendor_id = self._vendor_id
        if self._product_id is None:
            product_id = self._load_desc_from_qubesdb()["product ID"]
        else:
            product_id = self._product_id
        interfaces = "".join(repr(ifc) for ifc in self.interfaces)
        serial = self.serial if self.serial != "unknown" else ""
        return f"{vendor_id}:{product_id}:{serial}:{interfaces}"

    def _get_vendor_and_product_names(
        self, vendor_id: str, product_id: str
    ) -> Tuple[str, str]:
        """
        Return tuple of vendor's and product's names for the ids.

        If the id is not known, return ("unknown", "unknown").
        """
        return (
            self._load_usb_known_devices()
            .get(vendor_id, {})
            .get(product_id, ("unknown", "unknown"))
        )

    @classmethod
    def _load_usb_known_devices(cls) -> Dict[str, Dict[str, Tuple[str, str]]]:
        """
        List of known device vendors, devices and interfaces.

        result[vendor_id][device_id] = (vendor_name, product_name)
        """
        # Syntax:
        # vendor  vendor_name                       <-- 2 spaces between
        #       device  device_name                 <-- single tab
        #               interface  interface_name   <-- two tabs
        # ...
        # C class  class_name
        #       subclass  subclass_name         <-- single tab
        #               prog-if  prog-if_name   <-- two tabs
        if cls._usb_known_devices is not None:
            return cls._usb_known_devices
        result: Dict[str, Dict] = {}
        with open(
            HWDATA_PATH + "/usb.ids", encoding="utf-8", errors="ignore"
        ) as usb_ids:
            vendor_id: Optional[str] = None
            vendor_name: Optional[str] = None
            for line in usb_ids.readlines():
                line = line.rstrip()
                if line.startswith("#"):
                    # skip comments
                    continue
                if not line:
                    # skip empty lines
                    continue
                if line.startswith("\t\t"):
                    # skip interfaces
                    continue
                if line.startswith("C "):
                    # description of classes starts here, we can finish
                    break
                if line.startswith("\t"):
                    # save vendor, device pair
                    device_id, _, device_name = line[1:].split(" ", 2)
                    if vendor_id is None or vendor_name is None:
                        continue
                    result[vendor_id][device_id] = vendor_name, device_name
                else:
                    # new vendor
                    vendor_id, _, vendor_name = line[:].split(" ", 2)
                    result[vendor_id] = {}

        cls._usb_known_devices = result
        return cls._usb_known_devices


if AssignmentMode is not None:
    # set the value for non-legacy USBDevice
    USBDevice.SUPPORTED_ASSIGNMENT_MODES = frozenset(
        {AssignmentMode.MANUAL, AssignmentMode.ASK, AssignmentMode.AUTO}
    )


class USBProxyNotInstalled(qubes.exc.QubesException):
    pass


class QubesUSBException(qubes.exc.QubesException):
    pass


def modify_qrexec_policy(service, line, add):
    """
    Add/remove *line* to qrexec policy of a *service*.
    If policy file is missing, it is created. If resulting policy would be
    empty, it is removed.

    :param service: service name
    :param line: line to add/remove
    :param add: True if line should be added, otherwise False
    :return: None
    """
    path = f"/etc/qubes-rpc/policy/{service}"
    while True:
        with open(path, "a+") as policy:
            # take the lock here, it's released by closing the file
            fcntl.lockf(policy.fileno(), fcntl.LOCK_EX)
            # While we were waiting for lock, someone could have unlink()ed
            # (or rename()d) our file out of the filesystem. We have to
            # ensure we got lock on something linked to filesystem.
            # If not, try again.
            if os.fstat(policy.fileno()) != os.stat(path):
                continue

            policy.seek(0)

            policy_rules = policy.readlines()
            if add:
                policy_rules.insert(0, line)
            else:
                # handle also cases where previous cleanup failed or
                # was done manually
                while line in policy_rules:
                    policy_rules.remove(line)

            if policy_rules:
                with tempfile.NamedTemporaryFile(
                    prefix=path, delete=False
                ) as policy_new:
                    policy_new.write("".join(policy_rules).encode())
                    policy_new.flush()
                    try:
                        os.chown(
                            policy_new.name, -1, grp.getgrnam("qubes").gr_gid
                        )
                        os.chmod(policy_new.name, 0o660)
                    except KeyError:  # group 'qubes' not found
                        # don't change mode if no 'qubes' group in the system
                        pass
                os.rename(policy_new.name, path)
            else:
                os.remove(path)
        break


class USBDeviceExtension(qubes.ext.Extension):

    def __init__(self):
        super().__init__()
        # include dom0 devices in listing only when usb-proxy is really
        # installed there
        self.usb_proxy_installed_in_dom0 = os.path.exists(
            "/etc/qubes-rpc/qubes.USB"
        )
        self.devices_cache = collections.defaultdict(dict)
        self.autoattach_locks = collections.defaultdict(asyncio.Lock)

    async def _auto_attach_devices(self, vm):
        async with self.autoattach_locks[vm.uuid]:
            to_attach = {}
            assignments = get_assigned_devices(vm.devices["usb"])
            # the most specific assignments first
            for assignment in reversed(sorted(assignments)):
                for device in assignment.devices:
                    if isinstance(device, qubes.device_protocol.UnknownDevice):
                        continue
                    if device.attachment:
                        continue
                    if device.busy:
                        continue
                    if not assignment.matches(device):
                        print(
                            "Unrecognized identity, skipping attachment of device "
                            f"from the port {assignment}",
                            file=sys.stderr,
                        )
                        continue
                    # chose first assignment (the most specific) and ignore rest
                    if device not in to_attach:
                        # make it unique
                        to_attach[device] = assignment.clone(device=device)
            in_progress = set()
            for assignment in to_attach.values():
                in_progress.add(
                    asyncio.ensure_future(
                        self.attach_and_notify(vm, assignment)
                    )
                )
            if in_progress:
                await asyncio.wait(in_progress)

    @qubes.ext.handler("domain-init", "domain-load")
    def on_domain_init_load(self, vm, event):
        """Initialize watching for changes"""
        # pylint: disable=unused-argument
        vm.watch_qdb_path("/qubes-usb-devices")
        if event == "domain-load":
            # avoid building a cache on domain-init, as it isn't fully set yet,
            # and definitely isn't running yet
            current_devices = {
                dev.port_id: dev.attachment
                for dev in self.on_device_list_usb(vm, None)
            }
            self.devices_cache[vm.name] = current_devices
        else:
            self.devices_cache[vm.name] = {}

    async def attach_and_notify(self, vm, assignment):
        # bypass DeviceCollection logic preventing double attach
        device = assignment.device
        if assignment.mode.value == "ask-to-attach":
            allowed = await utils.confirm_device_attachment(
                device, {vm: assignment}
            )
            allowed = allowed.strip()
            if vm.name != allowed:
                return
        try:
            await self.on_device_attach_usb(
                vm, "device-pre-attach:usb", device, assignment.options
            )
        except qubes.exc.QubesException as e:
            # Do not interrupt attachments of other devices if this one fails.
            vm.log.warning("not attaching %s: %s", device, e)
            return
        await vm.fire_event_async(
            "device-attach:usb", device=device, options=assignment.options
        )

    def ensure_detach(self, vm, port):
        """
        Run this method if device is no longer detected.

        No additional action required in case of USB devices.
        """
        pass

    @qubes.ext.handler("domain-qdb-change:/qubes-usb-devices")
    def on_qdb_change(self, vm, event, path):
        """A change in QubesDB means a change in a device list."""
        # pylint: disable=unused-argument
        current_devices = dict(
            (dev.port_id, dev.attachment)
            for dev in self.on_device_list_usb(vm, None)
        )
        utils.device_list_change(self, current_devices, vm, path, USBDevice)

    @qubes.ext.handler("device-list:usb")
    def on_device_list_usb(self, vm, event):
        # pylint: disable=unused-argument

        if not vm.is_running() or not hasattr(vm, "untrusted_qdb"):
            return

        if (
            isinstance(vm, qubes.vm.adminvm.AdminVM)
            and not self.usb_proxy_installed_in_dom0
        ):
            return

        untrusted_dev_list = vm.untrusted_qdb.list("/qubes-usb-devices/")
        if not untrusted_dev_list:
            return
        # just get a list of devices, not its every property
        untrusted_dev_list = set(
            path.split("/")[2] for path in untrusted_dev_list
        )
        # optimization: one call for the whole listing
        busy_ports = backend_busy_ports(vm).get("usb", ())
        for untrusted_qdb_ident in untrusted_dev_list:
            if not usb_device_re.match(untrusted_qdb_ident):
                vm.log.warning("Invalid USB device name detected")
                continue
            port_id = untrusted_qdb_ident.replace("_", ".")
            yield USBDevice(
                Port(vm, port_id, "usb"), exported=port_id in busy_ports
            )

    @qubes.ext.handler("device-get:usb")
    def on_device_get_usb(self, vm, event, port_id):
        # pylint: disable=unused-argument
        if not vm.is_running():
            return

        qdb_ident = port_id.replace(".", "_")
        if vm.untrusted_qdb.list(f"/qubes-usb-devices/{qdb_ident}"):
            yield USBDevice(Port(vm, port_id, "usb"))

    @staticmethod
    def get_all_devices(app):
        for vm in app.domains:
            if not vm.is_running() or not hasattr(vm, "devices"):
                continue

            for dev in vm.devices["usb"]:
                # there may be more than one USB-passthrough implementation
                if isinstance(dev, USBDevice):
                    yield dev

    @qubes.ext.handler("device-list-attached:usb")
    def on_device_list_attached(self, vm, event, **kwargs):
        # pylint: disable=unused-argument
        if not vm.is_running():
            return

        for dev in self.get_all_devices(vm.app):
            if dev.attachment == vm:
                yield (dev, {})

    @qubes.ext.handler("device-pre-attach:usb")
    async def on_device_attach_usb(self, vm, event, device, options):
        # pylint: disable=unused-argument

        # Consumed here, it is not a property of the attachment.
        force = qubes.property.bool(None, None, options.pop("force", "no"))

        if options:
            raise qubes.exc.QubesException(
                "USB device attach does not support user options"
            )

        if not vm.is_running() or vm.qid == 0:
            # print(f"Qube is not running, skipping attachment of {device}",
            #       file=sys.stderr)
            return

        if not isinstance(device, USBDevice):
            # print("The device is not recognized as usb device, "
            #       f"skipping attachment of {device}",
            #       file=sys.stderr)
            return

        if device.attachment == vm:
            raise qubes.exc.DeviceAlreadyAttached(
                f"Device {device} is already attached to this VM ({vm})."
            )

        if device.attachment:
            # naming the holder would tell the caller about a qube it may
            # have no access to
            raise qubes.exc.DeviceAlreadyAttached(
                f"Device {device} is already attached to another VM."
            )

        # Check if any subdevice is already attached.
        attached_sub = find_attached_subdevice(device)
        if attached_sub is not None:
            subdevice, _frontend = attached_sub
            raise qubes.exc.DeviceUsed(
                f"Device {device} cannot be attached: its subdevice "
                f"{subdevice} is attached to another VM."
            )

        if device.busy:
            if not force:
                raise qubes.exc.DeviceUsed(
                    f"Device {device} is busy: it or one of its subdevices is "
                    "in use."
                )

        if not force:
            subdevices = untracked_subdevices(device)
            # Their local usage goes unreported, so the mount is torn away
            # mid-write and whatever was not flushed can be lost.
            if subdevices:
                names = ", ".join(str(sub) for sub in subdevices)
                raise qubes.exc.DeviceUsed(
                    f"VM {device.backend_domain.name} doesn't have sufficiently"
                    f" up-to-date version of qubes-utils. {device} contains "
                    f"subdevices ({names}) and attaching may result in loss "
                    "of some data. Repeat with --force to attach regardless."
                )

        stubdom_qrexec = (
            vm.virt_mode == "hvm"
            and vm.features.check_with_template("stubdom-qrexec", False)
        )

        name = vm.name + "-dm" if stubdom_qrexec else vm.name

        extra_kwargs = {}
        if stubdom_qrexec:
            extra_kwargs["stubdom"] = True

        # update the cache before the call, to avoid sending duplicated events
        # (one on qubesdb watch and the other by the caller of this method)
        self.devices_cache[device.backend_domain.name][device.port_id] = vm

        # set qrexec policy to allow this device
        policy_line = f"{name} {device.backend_domain.name} allow,user=root\n"
        modify_qrexec_policy(f"qubes.USB+{device.port_id}", policy_line, True)
        try:
            # and actual attach
            try:
                await vm.run_service_for_stdio(
                    "qubes.USBAttach",
                    user="root",
                    input=f"{device.backend_domain.name} "
                    f"{device.port_id}\n".encode(),
                    **extra_kwargs,
                )
            except subprocess.CalledProcessError as e:
                # pylint: disable=raise-missing-from
                if e.returncode == 127:
                    raise USBProxyNotInstalled(
                        "qubes-usb-proxy not installed in the VM"
                    )
                raise QubesUSBException(
                    f"Device attach failed: {sanitize_stderr_for_log(e.output)}"
                    f" {sanitize_stderr_for_log(e.stderr)}"
                )
        finally:
            modify_qrexec_policy(
                f"qubes.USB+{device.port_id}", policy_line, False
            )

    @qubes.ext.handler("device-pre-detach:usb")
    async def on_device_detach_usb(self, vm, event, port):
        # pylint: disable=unused-argument
        if not vm.is_running() or vm.qid == 0:
            return

        for attached, _options in self.on_device_list_attached(vm, event):
            if attached.port == port:
                break
        else:
            raise QubesUSBException(
                f"Device {port} not connected to VM {vm.name}"
            )

        # update the cache before the call, to avoid sending duplicated events
        # (one on qubesdb watch and the other by the caller of this method)
        backend = attached.backend_domain
        self.devices_cache[backend.name][attached.port_id] = None

        try:
            await backend.run_service_for_stdio(
                "qubes.USBDetach",
                user="root",
                input=f"{attached.port_id}\n".encode(),
            )
        except subprocess.CalledProcessError as e:
            # pylint: disable=raise-missing-from
            raise QubesUSBException(
                f"Device detach failed: {sanitize_stderr_for_log(e.output)}"
                f" {sanitize_stderr_for_log(e.stderr)}"
            )

    @qubes.ext.handler("device-pre-assign:usb")
    async def on_device_assign_usb(self, vm, event, device, options):
        # pylint: disable=unused-argument

        if options:
            raise qubes.exc.QubesException(
                "USB device assignment does not support user options"
            )

    @qubes.ext.handler("domain-start")
    async def on_domain_start(self, vm, _event, **_kwargs):
        # pylint: disable=unused-argument
        await self._auto_attach_devices(vm)

    @qubes.ext.handler("domain-shutdown")
    async def on_domain_shutdown(self, vm, _event, **_kwargs):
        # pylint: disable=unused-argument
        vm.fire_event("device-list-change:usb")
        # devices exposed by the shutting-down backend vm:
        # notify that they are gone and detach them from frontend vms
        utils.device_list_change(self, {}, vm, None, USBDevice)
        # devices attached to shutting-down frontend vm: notify detach
        utils.detach_attached_devices_on_shutdown(self, vm, USBDevice)
        if vm.uuid in self.autoattach_locks:
            del self.autoattach_locks[vm.uuid]

    @qubes.ext.handler("domain-resumed")
    async def on_domain_resumed(self, vm, _event, **_kwargs):
        # pylint: disable=unused-argument
        await self._auto_attach_devices(vm)

    @qubes.ext.handler("qubes-close", system=True)
    def on_qubes_close(self, app, event):
        # pylint: disable=unused-argument
        self.devices_cache.clear()
        self.autoattach_locks.clear()
