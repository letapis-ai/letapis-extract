# Office files from the test data of Apache POI

| File | Taken from | Licence |
|---|---|---|
| `SimpleMacro.docm` | [Apache POI](https://github.com/apache/poi), `test-data/document` | Apache-2.0, `LICENSE.apache-2.0.txt` and `NOTICE.poi.txt` |
| `SimpleMacro.pptm`, `testPPT.ppsx` | the same, `test-data/slideshow` | the same |
| `testVarious.xlsb`, `protected_passtika.xlsb` | the same, `test-data/spreadsheet` | the same |

In `protected_passtika.xlsb` two values of the encryption record are overwritten with `A`: a scanner of
secrets takes them for keys. The file stays a protected one.
