# SPEC からの適合検査

[English](conformance-checks.md)

検査器は指定した SPEC checkout を読み、実装側の registry から期待値を作らない。検査器はレビューした本文に固定する（[適合検査とSPECの版](conformance-spec-compatibility.ja.md)）。

## OEP v1 の適合の基準

このリポジトリの適合の試験が、OEP v1 への適合の基準である（[oep-spec の versioning §6](https://github.com/Open-Embedded-Probe/oep-spec/blob/main/docs/versioning.ja.md)）。
「OEP 1.0.0 に準拠」とは、このパッケージの 1.0.0 が対応する仕様の commit とその試験に合うことを言う。仕様は変わっていき、互換性は保証しない。

- [規則ごとの対応表](trace/README.ja.md)が、仕様の規則 1 つずつに、それを確かめる試験か、試験できない理由を結び付ける。
- 期待値は仕様の条項から作り、このクライアントや仮想ベンチの振る舞いからは作らない。
- 仕様の規則が変わったら、試験と対応表も一緒に直す。
- 文書と試験が食い違ったら、試験を正とし、文書を直す。対応表で試験の無い規則は、文書が正である。

検査器は仮想ベンチで試験し、実機には下の入口から同じ検査器を当てる。

## 検査の段階

検査結果は次の3段階に分ける。

| 段階 | すべての実装への適用 | 検査する契約 |
|---|---|---|
| core | 全 OEP 端点 | transport、要求/応答、拒否順序、再送、session、時間、資源寿命 |
| interface | 独自拡張を含む全インターフェース | 名前/revision/instance、describe/ops、TLV、共通の資源・購読・ページング規則。各機能で適用されるものを検査 |
| oep-interface | 実装する標準 OEP インターフェース | 各 op の動作・副作用・競合・異常系。独自拡張向けテストの雛形として再利用 |

`oep-conformance` は最初の2段階の一部を実行する。PASS は実行した項目だけの成功で、全体適合ではない。JSON の `full_conformance` は false、`levels` と `unchecked` に範囲を残す。OEP固有の動作検査は実行しない。

## 実行

`tests/equipment/.env.example` をコピーし、明示的に読み込む。設定は安定した port/名指しした USB/TCP、期待する unit ID、SPEC checkout、共有 lock、新規 JSON 出力先。SPEC は隣接 checkout を自動探索しない。私的設備台帳への依存はない。配線・target の指定はこのコア検査には不要。`OEP_CONFORMANCE_FRAMING=serial` では独立した COBS/CRC 検査器を使い、メッセージ検査に wire 検査と再接続検査を加える。`tcp` は明示した `tcp://HOST:PORT` に独立したlength検査器を使い、メッセージ検査に TCP 検査を加える。DNS-SDや隣接設定を自動探索しない。`client` は通常の client backend を使い、USB/TCPでもメッセージ検査を実行できる。

```sh
uv run --group dev --env-file tests/equipment/.env pytest tests/equipment/test_core_contract.py
# 同じ検査器のCLI入口
uv run --env-file tests/equipment/.env oep-conformance
```

出力先の親ディレクトリを先に用意する。結果のファイルを上書きしない。共有 lock を接続から close まで保持し、自分の session を終了する。forceは同じ検査器が取得したsession間の移譲だけを検査する。最初のopenが拒否されたらforceを送らない。別利用者のsessionは奪わない。pin 操作、設定変更、flash は行わない。仕様に合わない実装は FAIL として記録する。

## コアだけの仮想ベンチ

`virtual_bench_serve` に `--profile core-v1` を指定すると、コアだけの最小端点を起動する。このprofileはfn 0のみで、target/fixture/interface/resource/subscriptionを持たない。共通インターフェースやOEP固有opまでPASSしたとは扱わない。

```sh
uv run python -m oep_client.virtual_bench_serve --pty --profile core-v1
# またはTCP。表示されたPORTを明示して使う。
uv run python -m oep_client.virtual_bench_serve --tcp 0 --profile core-v1
```

表示されたportと `OEP_CONFORMANCE_UNIT_ID=virtual-core-1` を明示設定に入れる。必須の `tests/test_virtual_core.py` はraw-message、実際のPTY、loopback TCPで同じ公開検査器を使い、子processを終了まで管理する。通常のテストでは実機を開かない。

## 明示したTCP peerとの検査

同時に2接続を受け付ける設備では、`OEP_CONFORMANCE_TCP_PEER=tcp://HOST:PORT`（CLIでは `--tcp-peer`）を追加する。同じlistenerのaddressでよい。別listenerを指定する場合も同じ個体・boot・core/interface宣言を照合する。DNS-SDで候補を探さない。設定がなければ複数接続は未検査に残す。設定したのに接続できない・個体が違う場合はFAILであり、skipや単一接続へのfallbackにはしない。全TCP実装に同時接続数2を要求するものではない。

追加する検査はpeerの識別、共通lock/ownerと他sessionの拒否、応答の送り先、接続ごとの途中frameの分離、片側のclose後のlock保持、peerの過大length切断時のprimary保持。応答漏れの無応答観測は100ms、途中header待ちは300ms。JSONにprimary/peerのraw bytesと観測を残す。

close後はsession 0のpeerからlockを観測し、primaryを開き直して再照合する。元のsession Sの要求は新接続へ移さず、自分のownerを確認できた場合だけ別session Tでforceし、Tを同じ新接続でendする。識別・boot・owner・takeoverが不確かなら後続を止め、閉じた接続のsessionの後始末はleaseに任せる。同一sessionのTCP経路移動と再送は、primaryの接続を開き直すCORE-RECONNECT-*（session、replay、ended、lease、unread）で確かめる。

## raw USBとソフトウェアモデル

bulk/HIDには独立したraw adapter APIと、最小USBモデル、実機を開く `usb_hw`（descriptorとIN転送の終わりの検査を含む）がある（[USB検査ガイド](usb-conformance.ja.md)）。通常CLIのUSB `framing=client` はメッセージ検査だけで、モデルの成功を実機へ適用しない。

## 現在の粒度と限界

| 項目 | 検査 |
|---|---|
| confirm | magic/revision、固定部、frame/window/inflight、transport、boot ID |
| discovery | 個体照合、list の件数/境界/重複、describe のページング/末尾/不変性、ops の形、transport対応、max_op_ms、describe TLVのframe上限、ロック中の発見とconfirm後の履歴 |
| headers/TLV | 結果 role/corr/resolution/detail/長さ、固定部分後の未知応答TLV、拒否優先順、confirmの短さ/magic/revision範囲、要求TLVの短さ/長さ超過/ID 0（critical含む）/未知criticalと非critical |
| session | keepalive、他 session の lock 拒否、lease 下限/上限/既定、ownerの重複と同ID open、自然失効、header拒否とpayload拒否のleaseへの影響、自分が取得したsession間だけのforce |
| replay | 未実行でも最後の番号から前へ1〜32767でないcorrはresult_lost、拒否結果の保持、payloadを直した同corrの拒否、header検査と再送検査の優先順、完全一致結果または result_lost、同 corr の要求変更拒否、同 ID open 後の履歴、end後の再送、open再送による復活禁止、再送によるlease延長禁止 |
| u16 | 半周未満の前進、session 0 の独立性、65535 の次の 1 への一周 |
| serial wire | 全byte境界での分割、未知role frameと要求の結合、CRC/COBS破損、短い要求/未知roleの無応答、途中切断後の区切りでの回復、過大frameの無応答とgap後の回復。raw送受信、復号結果、観測時間も保存 |
| TCP wire | lengthのbyte分割・結合、length 0、短い要求・未知roleの無応答、frame gapを越える途中待ちでもフレームを保持、過大length時の切断。raw bytesとclose/resetを保存 |
| TCP peer（明示設定時） | 接続前の同一個体照合、共通lock/owner、応答の接続分離、途中headerの分離、primary切断後のlock保持、自分のsessionだけのtakeover、peer切断faultのprimaryからの分離 |
| reconnect（serial） | OS portを閉じて同じportを開き、confirm/個体/bootを再照合。sessionとlock、再送履歴、終了したsessionの履歴、close中のlease失効を検査。再起動や個体の不一致はFAILとして後続を止め、異なる端点へendを送らない |
| interface 共通 | 各 fn を独立に describe/ops/不変性/instance 検査。独自インターフェースにも同じ検査 |

各項目に条項、PASS/FAIL/BLOCKED、要求と応答 hex、経過時間を保存する。wireの復号・読み出し自体が失敗しても、その実行のraw送受信とerrorを保存する。過去のwire記録をその失敗へ転記しない。timeout/transport切断やcleanup失敗の後は回復を隠さず BLOCKED にし、実行全体は FAIL。設定が全くない任意の pytest 実機入口だけ SKIP。TCPのmax_frameが65535なら、u16でそれ以上のlengthを送れないため過大lengthの項目だけnot_applicableとし、その理由をpytestのskipに残す。設備不備のskipとは区別する。不完全な設定、アクセス権不足、個体違い、仕様違反は FAIL。

`result_lost` は仕様が許す保持サイズ上限を考慮して受ける。履歴の古い clock を送り直したとき、新しい時計値で completed を返せば再実行として失敗する。cacheの容量を実装固有の固定値と決めつけない。

複数target・各opの動作は未検査（ピンの解放は、実機の `python -m oep_client.conformance.release_hw` が、targetのGPIOの入力で電気的に確かめる）。serialではclientのencoder/decoderを使わず、CRCは標準ライブラリ、COBSと受信は別コードで確認する。OSのport排他とportの開閉だけclientを利用する。再接続はOS portのclose/openであり、USBの物理抜き差し・給電断・USB resetを模擬しない。DTR/RTSやbridge配線により再起動した場合、boot変化のFAILとして記録し、session保持の成否は確定しない。重複応答の検査は結果後30msの観測窓内、過大frameの無応答は宣言されたframe gap＋100msの観測窓内に限る。TCPは独立したlengthの受信・送信を使い、壊れた応答の後は立て直しで隠さず止める。framing=clientでは独立wire検査を実行しない。これらを埋める前に全コア準拠・全インターフェース準拠と名乗らない。

`oep-hardware preflight` は個体・宣言・open/end に限った別契約。portable C++、共有ベクタ、仮想テストの成功も、実機適合とは別に報告する。

registry/vector は `tests/vectors/SPEC_COMMIT` と `SPEC_SHA256` で固定し、通常試験はその snapshot を検査する。明示した `OEP_SPEC_DIR` があれば、同じ commit の upstream 内容も比較する。SPEC の HEAD が先へ進んでも自動では写さない。更新は `OEP_SPEC_DIR=/explicit/path OEP_SPEC_REF=<commit> tools/sync_registry.sh` で行う。

forceによる資源の解放は、実機の `python -m oep_client.conformance.force_hw` が、targetへのdebugの接続で確かめる（奪われたセッションの接続が消え、番号がno_resourceになり、奪った側の次の接続は新しい大きい番号）。資源寿命には[明示adapterによる補助検査](resource-conformance.ja.md)がある。通常CLIへ自動追加せず、購読・route切断・依存順・電気的idleを未検査として残す。

購読と通知は、実機の `python -m oep_client.conformance.notify_hw` が、名指した1本の線のロジックのキャプチャのストリーミングで確かめる（ロック、seqとposition、応答優先、置き換え、max_delay_ms、経路、end / forceで止まる）。購読・出来事の寿命には[外部刺激adapterの補助検査](subscription-conformance.ja.md)がある。raw通知と観測窓を保存する。data、応答優先、route、queue上限は未検査で、通常CLIには自動追加しない。

[data/eventとまとめ送りの補助検査](data-conformance.ja.md)。外部byte位置とloss-freeな刺激条件を明示し、閾値・first-byte delay・共通seq・分割・再送/同session openでの未送信データ保持を検査する。seq一周は単体で実際に一周分を生成して検証し、実時計・実機の結果と分ける。

[経路・writerの補助検査](route-conformance.ja.md)。応答/通知の経路、優先順位、未送信suffixのqueue上限、dropのseq、切断後のsession/資源/購読/履歴保持を確認する。実際のframing/OS buffer、経路別window/max_inflight、並行実行と実機切断は未検査。

[経路別受付と回復の補助検査](pipeline-conformance.ja.md)。count/byte境界を分離し、別接続の独立性と応答送信後の回復を確認する。超過拒否はSPEC上任意で、一般実機の必須条件に追加しない。

[混雑時のsession再送・拒否cache](replay-pressure-conformance.ja.md)。再送/見出し/session判定を混雑より先に適用し、拒否結果の再送とpeerのsession 0照会が共有履歴を壊さないことを確認する。Sはprimaryに固定し、別ID Tのforceで共有cacheが置換されることも確認する。

[応答送信とlease](lease-conformance.ja.md)。応答の生成時に更新し（core §6.1）、送信待ち/部分送信/送信完了/再送/前段の拒否では更新しない。送信待ちでの失効と、end/force後の古い応答での復活・誤更新を検査する。物理的な送信完了は未検査。

[再送cacheの保持上限](retention-conformance.ja.md)。要求/応答それぞれの境界、欠落marker、追い出しと未使用の古いcorr、拒否/end/同session openでの保持を確認する。要求が保持されていれば同一性を先に比較し、変更要求のmalformedを応答欠落のresult_lostと区別する。

[保持欠落とsession/boot寿命](retention-lifecycle-conformance.ja.md)。期限切れでは履歴を残し、異なるsessionでは置換し、新bootでは履歴/資源/送信待ちを無効にする。明示logical-model resetだけを許し、物理設備の再起動は行わない。

[corr u16の境界](corr-conformance.ja.md)。循環番号の前進、ちょうど半周とそれ以上の拒否、65535から1への一周、半周以上後ろの番号の拒否、SID 0の独立性、一周後のendと別sessionでの履歴の置換を検査する。

[result_lost後の状態読み直し](recovery-conformance.ja.md)。sample hostがwireだけでboot/sessionと現在の資源を確認し、結果不明の変更要求を新corrで再実行しないことを検査する。元のoutcomeはunknownのままとする。

[回復中のforceと経路単位の結果不明化](recovery-races-conformance.ja.md)。読み出し前/途中/最後のsession差し替えを検出し、全応答喪失・先頭だけ受信・全件未実行の3条件で、その経路の未解決要求だけをunknownにする。

corrは循環する（core §4.1、§5.1）。corrの循環・半周・記録の破棄は[corr検査](corr-conformance.ja.md)のWRAP/HALF-GAPS/WRAP-ENDで確認する。

[end/openの結果喪失からの回復](session-loss-conformance.ja.md)。同一要求を再送し、現在のsession状態も確認する。保存されたopenの成功を取得しても、期限切れなら利用を再開しない。result_lostから成功やlease値を推測しない。

[番号枯渇時の複数pending放棄と新経路での回復](exhausted-conformance.ja.md)は3条件で実施する。旧Sを移さず、解放をSID 0で確認してから別IDでopenする。旧要求のunknownと受信済み結果を保持する。

[全インターフェースの宣言検査](interface-conformance.ja.md)。名前のlabel、ops、共通タグ固定幅、channel、各位置のページング、session前後の不変性、未宣言op、instanceを分けて報告する。標準opやcommon部品の採用を名前から推測しない。

[採用を明示した位置付きストリーム](stream-conformance.ja.md)。readの非消費性・u64位置・gapと、marksのinclusiveページング・eviction・u32一周・時刻を検査する。persistent-fnの条件に限定し、資源型streamやcaptureへ自動適用しない。

[採用を明示したwrite受付とdebug完了結果](outcome-conformance.ja.md)。accepted/doneとsuccess/partial/failed、未知statusの失敗分類、再送時の副作用非重複を検査する。独自sampleの容量・payloadを明示し、物理配送やOEP固有debug opの適合とは分ける。

[資源を指定するstreamとdebug connectionの寿命](dependency-conformance.ja.md)。解放の依存順、resource addressing、buffer/queue保持、session終了、解放後のhistorical replayを検査する。標準consoleのmechanism制約や物理解放とは分ける。

[標準wire／console固有の宣言](oep-declaration-conformance.ja.md)。標準必須op・固有describe・SWIO clockを第三段階`oep-interface`で報告し、共通準拠やop動作の結果と分ける。

[標準wire attachとconsole open](attach-conformance.ja.md)。critical TLV・副作用前の拒否・方式/資源の制約と再送を第三段階で確認する。論理targetアクセスと電気的bringup/配送を分ける。

[標準wireの有限scan](scan-conformance.ja.md)。明示候補の先頭からの探索、全候補の事前検証、pin解放、識別子の基準と再送を第三段階で確認する。任意scanを明示提供する論理fixtureに限定する。

[標準consoleのSDI/DMDATA mailbox](mailbox-conformance.ja.md)。枠の境界、DATA0/DATA1の順序、sender queue、SDIゼロ長write、halt/debug中停止を第三段階で確認する。dmseq・実debug要求との調停・物理配送は未検査。

[probe側dmseq framing](dmseq-conformance.ja.md)。CRC・通番・SYN/D・pendingの再送とack、検出済みtarget reset、connection間の独立性とcloseを第三段階で確認する。target側timeoutや物理配送は未検査。

[target側dmseq](dmseq-target-conformance.ja.md)。置き直し、入力Hの重複抑止/空き不足、待たないこと、hostの有無（100 ms）とDを論理時計で確認する。独立probeとのmailbox往復も検査し、実時間下限・firmware統合とは分ける。

[riscv-dmのdmiとconsole調停](debug-conformance.ja.md)。dmiの構文・進捗・poll、任意のhalt/resume、同じconnectionのmailbox停止/復帰を第三段階で確認する。追加fnを含む全5 fnの共通宣言は第二段階で別に検査する。

[optional blockと状態復元](block-conformance.ja.md)。長さ・alignment・hart前提、bus値/進捗、GPR/DATA/abstractautoの復元とconsole保持を第三段階で確認する。物理abstract commandや復元失敗は未検査。

[optional stepと再停止](step-conformance.ja.md)。PC/movedの成功時と失敗時、prvとDATAの保持、再停止とstep_left、console調停と再送を第三段階で確認する。物理命令・CSR操作と待ち時間は未検査。

[optional resetとDM復帰](reset-conformance.ja.md)。modeごとの成功条件、DM応答待ち、havereset、reset/restart markとdmseq再同期を第三段階で確認する。物理ndmresetと実行確認の手順は未検査。

[optional runとloader状態](run-conformance.ja.md)。stopped/status/PC/値と経過時間、host変更の保持、scratch復元、事前拒否とprogram後のbus値を第三段階で確認する。物理CPU実行と実時間は未検査。

[wireのattachオプション](wire-options-conformance.ja.md)。reset channel/hold/競合とDM復帰、idle_clock、SWD targetselの同一性とdetach/endでのピン解放を第三段階で検査する。scanオプションと電気的適合は未検査。

[scanのidle_clock/targetsel](scan-options-conformance.ja.md)。単一の明示targetsel、候補全体の事前検査、探索中のidle levelsと候補ごとのピン解放を第三段階で確認する。物理waveform/時間は未検査。

線の再試行の[論理検査](retry-conformance.ja.md)では、host DMIの曖昧配送後の非再送、
busy、probe内部の読み、失敗後の駆動解放と正常idle復帰を分けて確認する。
応答後の線切れ解放と物理波形は未検査。

線切れの[論理検査](cut-conformance.ja.md)では、要求応答の書き出し後の依存資源解放、
consoleのlink-lost/closed、成功後の履歴消去と他connectionの保持を確認する。
実transport配送とwriter並行性は未検査。

[標準資源のwriter lease検査](writer-lease-conformance.ja.md)。
実行中の停止、送信時の再開始、writer待ち中の期限切れ、古いtokenによる所有権復活防止を
明示logical clockで確認する。このfixtureの共通宣言とcut検査は第二/第三段階へ分ける。

[登録標準opの検査](registered-ops-conformance.ja.md)は明示した標準インターフェースの必須opと任意opの組を
第三段階で確認する。実動作を呼ばず、宣言だけのfixtureを完全probeと扱わない。
必須describe metadataと固有payload/副作用は追加検査が必要。

[選択したdescribe metadata](selected-metadata-conformance.ja.md)はrestart/RISC-V/ARM-ADIのfnを選ぶ。
必須tag、固定幅、blockのmax_length、ARM-ADIのfeaturesにbitが無いことを検査する。
他のmetadataと広告opの実動作は別途検査が必要。

[fixture系describe metadata](fixture-metadata-conformance.ja.md)はGPIO/UART/I2C/SPIを明示して検査する。
GPIO入力mode、UART formatsとTX role、I2C/SPIの固定形とframe上限、SPI modes、任意stretch/cs_setupの条件を確認する。
広告opの動作とpin/plan lifetimeは別途検査が必要。

[captureのdescribe](capture-metadata-conformance.ja.md)はlogic/analog/capture-groupのfnを明示し、繰り返しmetadataの形、
featuresの形、mode・rate・triggerの形を検査する。opの実動作は別途必要。

[GPIOとplanの動作](gpio-conformance.ja.md)は明示fixtureで、事前拒否、fn別原子置換、駆動順序、
set/read、再送とidle復元を第三段階で確認する。物理pin/他fixture/永続configは未検査。

[GPIO planでのcore寿命](gpio-lifecycle-conformance.ja.md)。
明示時計で期限切れ、force、同じIDのopen、再送履歴、lease更新/非更新とpin/plan解放を確認する。

[UART固有動作](uart-conformance.ja.md)。
configure、受信/送信、TX idle、再送、plan再作成とend/expiry/forceを確認する。
[UARTへの共通stream適用](uart-stream-conformance.ja.md)は、streamの検査のassertをplan所有の寿命に合わせて使う。

console §2に従うresync/D/CRCのmarkと無効flagの誤通知も検出する。繰り返し観測のmark数は固定しない。

[I2C targetの固有検査](i2c-conformance.ja.md)。
RX/TX FIFO、ACK、overflow、stretch/configure、再送の非重複、plan寿命を4構成で確認する。

[SPI targetの固有検査](spi-conformance.ja.md)。
mode/bit順/CS、部分byte、arm/overflow/FIFO、再送、CS有効時を含むplan寿命を2構成で確認する。

[logic captureの固有検査](logic-conformance.ja.md)。
query/configure、one-shot/repeat、世代、read/区画/release、short/error、plan寿命を明示sampleで確認する。

[analog成功payloadの検査](analog-payload-conformance.ja.md)。
layout/actual値/scale/skew/frontend/reference、calibrationと既知raw sampleを独立に確認する。
実行・拒否・世代・資源寿命・通知と全analog操作の適合は検査しない。
