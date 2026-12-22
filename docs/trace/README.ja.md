# oep-spec の規則ごとの対応表

[English](README.md)

`tools/spec_units.py` が oep-spec の core / transports / 各インターフェース文書から規範の単位（箇条、番号つきの手順、表の
データ行）を節ごとに抜き出し、`<文書>:<節>:<番号>`（見出しより前は `pre`）の ID を振る。`<文書>.json` は単位ごとに、
それを確かめる試験（`verify`）と、違反を見破る故障注入の試験（`mutants`）の pytest の ID、または除外の理由（`excluded`:
情報だけの行、参照の一覧、このリポジトリが模せない電気的な線や target 側の規則など）を持つ。

```sh
.venv/bin/python tools/check_trace.py ../oep-spec          # 全文書: 漏れ・ずれ・試験の有無と合否を確かめる
```

`check_trace.py` は、仕様のすべての単位が表にあること、本文の先頭が一致すること、除外でない単位に試験があること、
挙げた試験が集められて通ることを確かめ、どれかが欠ければ PROBLEM を出して失敗する。問題が無ければ、確かめた文書の SHA-256 を
表の `sha256` に書く。`tests/test_trace_table.py` はそれを取り込んだ仕様（`tests/spec/DOCS_SHA256`）と比べるので、文書の変わった仕様を
取り込んだら、表を直して `check_trace.py` を通す。

この表が挙げる試験は、OEP v1 への適合の基準である（[SPEC からの適合検査](../conformance-checks.ja.md)）。除外した規則は、文書が正である。
