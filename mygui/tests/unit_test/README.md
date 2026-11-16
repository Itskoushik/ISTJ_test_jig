# Unit and regression tests

Only automated unit and regression tests belong here. The parent `tests/`
package also contains application self-test procedures; those are runtime
workflows and must remain in the parent directory.

Run from the `mygui/` project directory with the project interpreter:

```powershell
.\Scripts\python.exe -m unittest discover -s tests\unit_test -t . -v
```

These tests use mocks and do not open physical instruments or ports.
