"""Run the Bluetooth menu against a fake BlueZ under dbus-run-session."""
import os
import sys
from pathlib import Path

from gi.repository import Gio, GLib

os.environ["DBUS_SYSTEM_BUS_ADDRESS"] = os.environ["DBUS_SESSION_BUS_ADDRESS"]
bus = Gio.bus_get_sync(Gio.BusType.SESSION)
adapter = "/org/bluez/hci0"
device = adapter + "/dev_AA_BB_CC_DD_EE_FF"
paired = Path.home() / "paired"
flags = Gio.DBusCallFlags.NONE
agent = None


def handle(bus, sender, path, interface, method, params, invocation):
    global agent
    print(method, flush=True)
    if method == "GetManagedObjects":
        objects = {
            adapter: {"org.bluez.Adapter1": {"Address": GLib.Variant("s", "A8:E2:91:14:CA:41")}},
            device: {"org.bluez.Device1": {
                "Address": GLib.Variant("s", "AA:BB:CC:DD:EE:FF"),
                "Adapter": GLib.Variant("o", adapter),
                "Alias": GLib.Variant("s", "FIIO"),
                "Paired": GLib.Variant("b", paired.exists()),
            }},
        }
        invocation.return_value(GLib.Variant("(a{oa{sa{sv}}})", (objects,)))
        return
    if method == "RegisterAgent":
        agent = sender, params.unpack()[0]
    elif method == "Pair":
        assert sender == agent[0]
        try:
            prompt = os.getenv("BT_PROMPT", "RequestConfirmation")
            args = (GLib.Variant("(ou)", (device, 1234)) if prompt == "RequestConfirmation"
                    else GLib.Variant("(o)", (device,)))
            reply = bus.call_sync(*agent, "org.bluez.Agent1", prompt, args, None, flags, 2000)
            if prompt == "RequestPasskey":
                assert reply.unpack() == (1234,)
            elif prompt == "RequestPinCode":
                assert reply.unpack() == ("001234",)
        except GLib.Error as error:
            invocation.return_dbus_error("org.bluez.Error.AuthenticationRejected", error.message)
            return
        paired.touch()
    elif method == "Set":
        assert paired.exists() and params.unpack() == ("org.bluez.Device1", "Trusted", True)
    elif method in ("Connect", "ConnectProfile"):
        if method == "ConnectProfile":
            assert params.unpack() == ("0000110b-0000-1000-8000-00805f9b34fb",)
        if os.getenv("FAIL_CONNECT") == "all" or (
                method == "Connect" and os.getenv("FAIL_CONNECT")):
            invocation.return_dbus_error("org.bluez.Error.Failed", "profile-unavailable")
            return
        (Path.home() / "connected").touch()
    invocation.return_value(None)


def register(path, interface, methods):
    xml = f'<node><interface name="{interface}">{methods}</interface></node>'
    bus.register_object(path, Gio.DBusNodeInfo.new_for_xml(xml).interfaces[0], handle, None, None)


register("/", "org.freedesktop.DBus.ObjectManager",
         '<method name="GetManagedObjects"><arg type="a{oa{sa{sv}}}" direction="out"/></method>')
register("/org/bluez", "org.bluez.AgentManager1",
         '<method name="RegisterAgent"><arg type="o"/><arg type="s"/></method>'
         '<method name="UnregisterAgent"><arg type="o"/></method>')
register(device, "org.bluez.Device1", '<method name="Pair"/><method name="Connect"/>'
         '<method name="ConnectProfile"><arg type="s"/></method>')
register(device, "org.freedesktop.DBus.Properties",
         '<method name="Set"><arg type="s"/><arg type="s"/><arg type="v"/></method>')
bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
              "RequestName", GLib.Variant("(su)", ("org.bluez", 0)), None, flags, 2000)
loop = GLib.MainLoop()
menu = Gio.Subprocess.new(sys.argv[1:], Gio.SubprocessFlags.NONE)
menu.wait_async(None, lambda *args: loop.quit())
loop.run()
sys.exit(menu.get_exit_status())
