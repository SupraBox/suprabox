"""Pure WebAssembly converter. No imports, WASI, filesystem or networking."""
import base64
import resource
import sys

MAX_ENCODED = 192 * 1024
MAX_INPUT = 2 * 1024**2
MAX_OUTPUT = 256 * 1024
MEMORY = 16 * 1024**2


def main():
    resource.setrlimit(resource.RLIMIT_CPU, (4, 4))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # Bound native compilation allocations as well as guest linear memory.
    if sys.platform == 'linux':
        ceiling = 512 * 1024**2
        resource.setrlimit(resource.RLIMIT_AS, (ceiling, ceiling))
    encoded = sys.stdin.buffer.readline(MAX_ENCODED+2)
    if not encoded.endswith(b'\n') or len(encoded)>MAX_ENCODED+1:
        raise ValueError()
    binary = base64.b64decode(encoded[:-1], validate=True)
    if not binary.startswith(b'\0asm\x01\0\0\0'):
        raise ValueError()
    raw = sys.stdin.buffer.read(MAX_INPUT+1)
    validate = sys.argv[1:] == ['--validate']
    if len(raw)>MAX_INPUT or (validate and raw) or (not validate and (sys.argv[1:] or not raw)):
        raise ValueError()

    import wasmtime as w
    cfg = w.Config()
    cfg.consume_fuel = True
    cfg.parallel_compilation = False
    cfg.wasm_threads = False
    cfg.wasm_multi_memory = False
    cfg.wasm_memory64 = False
    cfg.memory_reservation = MEMORY
    cfg.memory_reservation_for_growth = 0
    cfg.memory_guard_size = 65536
    engine = w.Engine(cfg)
    module = w.Module(engine, binary)
    if module.imports:
        raise ValueError()
    types = {item.name:item.type for item in module.exports}
    mem, func = types.get('memory'), types.get('convert')
    if not isinstance(mem,w.MemoryType) or mem.is_shared or mem.is_64 or mem.limits.min*mem.page_size>MEMORY:
        raise ValueError()
    if not isinstance(func,w.FuncType) or func.params != [w.ValType.i32()] or func.results != [w.ValType.i32()]:
        raise ValueError()
    if validate:
        return

    store = w.Store(engine)
    store.set_limits(memory_size=MEMORY,table_elements=4096,instances=1,tables=1,memories=1)
    store.set_fuel(15_000_000)
    exports = w.Instance(store,module,[]).exports(store)
    memory = exports['memory']
    if len(raw)>memory.data_len(store):
        raise ValueError()
    memory.write(store,raw,0)
    size = exports['convert'](store,len(raw))
    if type(size)!=int or not 0<size<=MAX_OUTPUT or size>memory.data_len(store):
        raise ValueError()
    sys.stdout.buffer.write(memory.read(store,0,size))


if __name__=='__main__':
    try:
        main()
    except Exception:
        sys.exit(1)
