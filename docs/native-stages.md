# Native stage interfaces

All four native extensions are built with CMake + nanobind 3.1.0 via `engineering/scripts/build_native_dependencies.py`.

## Active ABI versions

```toml
_tm1_geometry = { INTERFACE_VERSION = 5, PHASE_INTERFACE_VERSION = 2 }
_tm1_preparation = { INTERFACE_VERSION = 5, A1_INTERFACE_VERSION = 1 }
_tm1_solver = { INTERFACE_VERSION = 3, A1_INTERFACE_VERSION = 1 }
_tm1_result = { INTERFACE_VERSION = 3, A1_INTERFACE_VERSION = 1 }
```

Binding entry points:

- `_tm1_geometry`: [geometry_module.cpp](../native/bindings/geometry_module.cpp)
- `_tm1_preparation`: [preparation_module.cpp](../native/bindings/preparation_module.cpp)
- `_tm1_solver`: [solver_module.cpp](../native/bindings/solver_module.cpp) (`solver_plane*.cpp`, `solver_volume*.cpp`)
- `_tm1_result`: [result_module.cpp](../native/bindings/result_module.cpp)

## Binding and loading rules

- `src/tm1/cpp_interface/extensions.py` loads at most one build of each stage per process (byte-identical copies share the loaded image; switching builds requires a new process).
- Bindings hold the GIL while unpacking/creating Python objects, copy/detach outputs into owned buffers, and release the GIL (`nb::gil_scoped_release`) around heavy native computation.
- `_tm1_preparation` and `_tm1_solver` link static CoolProp independently; `_tm1_geometry` and `_tm1_result` have no CoolProp dependency.
- All array inputs and outputs are contiguous `float64` (fields/coordinates) or `int32` (zone labels).
