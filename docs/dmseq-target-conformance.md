# Logical checks of target-side dmseq

[日本語](dmseq-target-conformance.ja.md)

`TargetDmseqChecks` checks the target rules and "Whether a host is there" of the selected SPEC's `target-console-dmseq.ja.md`
in the third stage `oep-interface`. Pass `Checks(send, registry, unit)` and
`SampleTargetDmseqAdapter(source)` explicitly and call `TargetDmseqChecks(checks, adapter).run()`.
The public code does not search for equipment or private benches.

The target is a logical fixture with an explicit presence time of 100 ms, a not-known time of 1 s, input capacity of 2 bytes and output queue capacity of
6 bytes. These capacities are not required of general implementations. This result alone is not reported as meeting the spec's
real-time rules.

- begin() places an empty SYN frame for the 4 combinations of initial S/A, and before an answer it is not known (no host taken as there).
- target payload 0 to 6, write order DATA1→DATA0, CRC and S/A/SYN/D.
- A bit 7=1 word that is not its own is placed again; its own word is left as it is. DATA0=0, invalid M/CRC and K != S place the
  same frame again and neither accept input nor take the host as there.
- No waiting: a write while no host is there returns at once, is discarded and leaves the frame placed.
- The presence boundary 99/100 ms after the last valid answer.
- While not known: a write goes into the buffer without waiting and gets through when a host comes (no D). What does not fit is
  discarded, and D goes on the frame of the first byte after the discard (not on the frame of the bytes before it). At the 999/1000 ms
  boundary from begin() it becomes not there and the buffer is discarded.
- After the target itself was away (more than 100 ms between looks) it becomes not known; exactly 100 ms makes it not there.
- D: set on the first data frame after a discard (not on an empty frame), cleared once it got through. Bytes queued when the host
  goes away are discarded; the frame already placed stays and gets through to a later host.
- A duplicate input of H is not passed twice; a new H is accepted even with the same content. M=0 does not update A.
- When the input is full/short, the payload and A are not accepted, and the same H is accepted after space recovers.
- The output queue is sent in order from the head. A logical mailbox round trip with an independent probe model checks OEP write/read,
  backpressure of target input, pending retention and resend, and duplicate suppression.

The `Target` of the independent `TargetDmseqModel` has an explicit logical clock.
It is stimulated with `target_begin(s, a)`, `target_host_word(u32)`, `target_service(advance_ms)`,
`target_write_output(bytes)` and `target_read_input(count)`.
`target_link_poll(stream)` connects a live dmseq stream with the target's word and advances both once.
Snapshots of both target and probe and the DATA0/DATA1 operations of each poll are stored in the adapter trace.
The expected CRC is computed by polynomial division on the checking side, not by referring to the model's bitwise computation.

The unit tests include fault injection, missing preconditions and no-change checks for invalid stimuli.
They detect DATA1 order, a presence time too short or too long, treating 0 as an ack, stopping on a foreign word, placing over its own
word, accepting invalid M, an invalid answer taken as the host there, keeping a write while no host is there, discarding a write while not known, a not-known time too short or too long, D on the bytes before a discard, missing that the target was away, D missing / kept / on an
empty frame, queued bytes kept after the host went, a frame left unplaced, ack on duplicate/full input, A updated by an empty ack,
SYN kept, reversed output, and reversed input in a round trip.

`full_conformance` is false. Real time, the clock while interrupts are disabled, target firmware integration, other capacities,
waiting at the host's pace when the queue is full, and OEP resync/D/framing mark conditions are not checked. Even if the outer runner
uses a real clock, the times of this target fixture are reported separately as results of the logical clock.

```sh
uv run pytest -q tests/test_conformance_dmseq_target.py
```
