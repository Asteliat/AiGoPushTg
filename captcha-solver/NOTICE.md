# Third-party notices

* `assets/charset.json` — character table taken from
  [ddddocr-rs](https://github.com/mzdk100/ddddocr-rs) (MIT), a Rust port of the Python
  [ddddocr](https://github.com/sml2h3/ddddocr) project.
* `models/common_old.onnx` — OCR model from the `ddddocr` PyPI package 1.6.1 (MIT).
  It is not committed: `scripts/fetch_ocr_model.py` downloads and extracts it.
* [ONNX Runtime](https://onnxruntime.ai/) (MIT) is used through the `ort` crate.

The MIT license text of the ddddocr project:

```
The MIT License (MIT)

Copyright (c) 2022 ddddocr contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
