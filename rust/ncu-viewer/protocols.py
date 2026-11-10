"""Generate low-level Rust libwayland calls/listeners from the committed XML.

Only ABI marshalling is generated; connection, scheduling and all viewer state
live in Rust. Protocol interface metadata is compiled from wayland-scanner C.
"""
import sys
from pathlib import Path
import xml.etree.ElementTree as ET

root, output = map(Path, sys.argv[1:])
interfaces = {}
for path in [Path('/usr/share/wayland/wayland.xml'), *sorted((root / 'protocols').glob('*.xml'))]:
    for interface in ET.parse(path).getroot().findall('interface'):
        interfaces[interface.attrib['name']] = interface
selected = {'wl_seat', 'wl_pointer', 'wl_display', 'wl_registry', 'wl_callback', 'wl_output', 'wl_shm', 'wl_shm_pool', 'wl_buffer', 'wl_surface', 'ncu_control_v1', 'zwlr_screencopy_manager_v1', 'zwlr_screencopy_frame_v1', 'zwp_linux_dmabuf_v1', 'zwp_linux_buffer_params_v1', 'zwlr_virtual_pointer_manager_v1', 'zwlr_virtual_pointer_v1', 'zwp_virtual_keyboard_manager_v1', 'zwp_virtual_keyboard_v1', 'zwp_relative_pointer_manager_v1', 'zwp_relative_pointer_v1', 'zwp_pointer_constraints_v1', 'zwp_locked_pointer_v1'}
listeners = {'wl_pointer', 'wl_registry', 'wl_callback', 'wl_output', 'ncu_control_v1', 'zwlr_screencopy_frame_v1', 'zwp_linux_dmabuf_v1', 'zwp_linux_buffer_params_v1', 'zwp_relative_pointer_v1', 'zwp_locked_pointer_v1'}
def camel(s):
    return ''.join(x.capitalize() for x in s.split('_'))
def typ(a):
    return {'uint': 'u32', 'int': 'i32', 'fixed': 'i32', 'fd': 'i32', 'object': '*mut Proxy', 'new_id': '*mut Proxy', 'string': '*const c_char', 'array': '*mut c_void'}[a.attrib['type']]
lines = ['// Generated from protocol XML. Do not edit.', 'use super::ffi::*;', 'use std::{ffi::{c_char,c_void,CStr}, cell::RefCell};', '#[derive(Debug)] pub enum Event {']
for name in sorted(listeners):
    for event in interfaces[name].findall('event'):
        fields = ['object: *mut Proxy']
        fields += [f"{a.attrib['name']}: " + ('String' if a.attrib['type'] == 'string' else typ(a)) for a in event.findall('arg')]
        lines.append(f"{camel(name+'_'+event.attrib['name'])} {{ {', '.join(fields)} }},")
lines += ['}', '#[derive(Default)] pub struct Events(pub RefCell<Vec<Event>>);', 'extern "C" {']
for name in sorted(interfaces):
    lines.append(f'pub static {name}_interface: Interface;')
lines += ['}']
for name in sorted(selected):
    interface = interfaces[name]
    for opcode, request in enumerate(interface.findall('request')):
        args = request.findall('arg')
        if any(a.attrib['type'] == 'new_id' and 'interface' not in a.attrib for a in args):
            continue # registry_bind below handles dynamic interfaces
        params = ['object: *mut Proxy'] + [f"{a.attrib['name']}: {typ(a)}" for a in args if a.attrib['type'] != 'new_id']
        new = next((a for a in args if a.attrib['type'] == 'new_id'), None)
        result = ' -> *mut Proxy' if new is not None else ''
        iface = f"&raw const {new.attrib['interface']}_interface" if new is not None else 'std::ptr::null()'
        marshalled = ['std::ptr::null_mut::<c_void>()' if a.attrib['type'] == 'new_id' else a.attrib['name'] for a in args]
        flags = '1' if request.attrib.get('type') == 'destructor' else '0'
        call = f"wl_proxy_marshal_flags(object, {opcode}, {iface}, wl_proxy_get_version(object), {flags}{', ' if marshalled else ''}{', '.join(marshalled)})"
        lines.append(f"pub unsafe fn {name}_{request.attrib['name']}({', '.join(params)}){result} {{ {call}{'' if new is not None else ';'} }}")
    if name not in listeners:
        continue
    fields, values = [], []
    for event in interface.findall('event'):
        args = event.findall('arg')
        function = name + '_' + event.attrib['name'] + '_event'
        params = ['data: *mut c_void', 'object: *mut Proxy'] + [f"{a.attrib['name']}: {typ(a)}" for a in args]
        fields.append(f"pub {event.attrib['name']}: unsafe extern \"C\" fn({', '.join(['*mut c_void','*mut Proxy'] + [typ(a) for a in args])})")
        values.append(f"{event.attrib['name']}: {function}")
        names = ['object'] + [a.attrib['name'] for a in args]
        convert = [f"let {a.attrib['name']} = if {a.attrib['name']}.is_null() {{ String::new() }} else {{ CStr::from_ptr({a.attrib['name']}).to_string_lossy().into_owned() }};" for a in args if a.attrib['type'] == 'string']
        lines.append(f"unsafe extern \"C\" fn {function}({', '.join(params)}) {{ {' '.join(convert)} (*(data as *const Events)).0.borrow_mut().push(Event::{camel(name+'_'+event.attrib['name'])} {{ {', '.join(names)} }}); }}")
    lines += [f"#[repr(C)] struct {camel(name)}Listener {{ {', '.join(fields)} }}", f"static {name.upper()}_LISTENER: {camel(name)}Listener = {camel(name)}Listener {{ {', '.join(values)} }};", f"pub unsafe fn {name}_listen(object: *mut Proxy, events: &Events) {{ wl_proxy_add_listener(object, (&raw const {name.upper()}_LISTENER).cast(), (events as *const Events).cast_mut().cast()); }}"]
output.write_text('\n'.join(lines) + '\n')
