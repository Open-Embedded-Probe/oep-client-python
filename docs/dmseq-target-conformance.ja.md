# target側dmseqの論理検査

[English](dmseq-target-conformance.md)

`TargetDmseqChecks`は選択SPECの`target-console-dmseq.ja.md`のtarget規則と「host の有無」を
第三段階`oep-interface`で検査する。`Checks(send, registry, unit)`と
`SampleTargetDmseqAdapter(source)`を明示して`TargetDmseqChecks(checks, adapter).run()`を呼ぶ。
公開コードから設備・私的ベンチを探索しない。

対象はhostの有無を決める時間100 ms、分からない間の長さ1 s、入力容量2 byte、出力queue容量6 byteを明示した論理fixtureである。
この容量を一般実装へ要求しない。仕様の実時間の規則を、この結果だけで満たしたとは報告しない。

- 初期S/Aの4組合せで、begin()はSYN付きの空フレームを置き、答えの前は分からないとする（居るとしない）。
- target payload 0〜6、DATA1→DATA0の書込み順、CRC・S/A/SYN/D。
- 自分と異なるbit 7=1 wordは置き直し、自分のwordはそのままにする。DATA0=0、不正M/CRC、K != Sは同じframeを置き直し、
  入力を受け付けず、hostを居るとしない。
- 待たない: hostが居ない間の書込みはすぐ戻り、捨てられ、フレームは置かれたまま。
- 最後の有効な答えから99/100 msの境界。
- 分からない間: 書込みは待たずに置き場に入り、hostが来れば渡る（Dなし）。入らない分は捨て、Dは捨てた後の最初のbyteのフレームに立つ
  （捨てる前のbyteのフレームには立てない）。begin()から999/1000 msの境界で居ないになり、置き場を捨てる。
- target自身が止まっていた後（見回りの間が100 msを超えた）は分からないになり、ちょうど100 msなら居ないになる。
- D: 捨てた後の最初のデータのフレームに立ち（空フレームには立てない）、渡ったら下ろす。hostが居なくなったときに置き場にあった
  byteは捨て、すでに置いたフレームは残り、後から来たhostに渡る。
- Hの重複入力を二度渡さず、同内容でも新Hなら受け取る。M=0ではAを更新しない。
- 入力が満杯/不足ならpayloadとAを受け付けず、空き回復後の同じHを受理する。
- 出力queueを先頭順に送る。独立probeモデルとの論理mailbox往復で、OEP write/read、
  target入力のbackpressure、pending保持と再送、重複抑止を確認する。

独立`TargetDmseqModel`の`Target`は明示的な論理時計を持つ。
`target_begin(s, a)`、`target_host_word(u32)`、`target_service(advance_ms)`、
`target_write_output(bytes)`、`target_read_input(count)`で刺激する。
`target_link_poll(stream)`は生きたdmseq streamとtargetのwordを接続し、双方を1回進める。
target/probe双方のsnapshotとpollごとのDATA0/DATA1操作をadapter traceへ保存する。
CRCの期待値は検査側の多項式除算で計算し、モデルのbit逐次計算を参照しない。

単体試験に誤動作注入、前提不足、不正刺激の無変更確認を含む。
DATA1順序、短すぎる・長すぎるhostの有無の時間、0のack化、外来wordへの停止、自分のwordへの置き直し、不正Mの受付、
不正な答えでhostを居るとすること、hostが居ない間の書込みの保持、分からない間の書込みの破棄、短すぎる・長すぎる分からない間、捨てる前のbyteへのD、止まっていた後の見落とし、Dの欠落・残り・空フレームへのD、hostが居なくなった後の
置き場の保持、フレームを置かないこと、入力重複/満杯時ack、空ackのA更新、SYN保持、出力逆順、往復時の入力逆順を検出する。

`full_conformance`はfalse。実時間・割込み禁止中のclock、target firmware統合、別容量、置き場が満ちたときにhostの速さで
待つこと、OEP resync/D/framing markの条件は未検査。外側のrunnerが実時計を使っても、このtarget fixtureの時間は
論理時計の結果として分けて報告する。

```sh
uv run pytest -q tests/test_conformance_dmseq_target.py
```
