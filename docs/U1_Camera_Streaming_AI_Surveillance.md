<!-- review-only-local-deployment-boundary -->
> **Review only — do not merge or deploy.**
> This draft is open only for technical evaluation. No merge, implementation, or
> local deployment is authorized. Do not install, enable, or deploy anything
> described here in our local environment or on any of our physical printers
> without separate explicit approval from the owner.

# Proposal: hardware-encoded camera streaming for AI surveillance

## Summary

Evaluate adding a hardware-encoded H.264 camera stream (RTSP and/or WebRTC,
15–25 fps at 1080p) to the Snapmaker U1, so a print-farm manager can run AI
surveillance (spaghetti/failure detection, progress estimation) against a real
video feed instead of the ~4 fps JPEG snapshots the stock firmware produces
today. The U1 host has enough RAM and a hardware video encoder to do this
without endangering G-code processing; the binding constraints are total CPU
and the 2.4 GHz Wi-Fi link, both addressed by the pilot plan below.

This document is a proposal only. It changes no code, no configuration, and no
printer behavior.

## Problem, measured on production units

The stock firmware exposes no video stream. Its camera service rewrites one
1920×1080 JPEG (`monitor.jpg`, ~107 KB) a few times per second, and clients
poll it over Moonraker's file API:

- ~4.3 distinct frames/s produced by the printer (64 distinct frames / 15 s).
- Fetch round trip over the printer's 2.4 GHz Wi-Fi: 61–220 ms (~106 ms avg),
  ~8 Mbps effective per printer for this file alone.
- After optimizing the receiver (persistent connection, pacing at the observed
  frame period, sequence-based long-polling to the browser), the farm now
  delivers 3.7 fps with fresh frames — i.e. the receiver is no longer the
  bottleneck; the ~5 fps source is.

JPEG polling cannot scale to AI surveillance: 15 fps of 1080p JPEG would need
>12 Mbps per printer of shared 2.4 GHz airtime, and frame timing jitter makes
motion analysis unreliable. H.264 at 1080p15 is roughly 1–2 Mbps with regular
keyframes, which both the encoder hardware and the network can sustain.

## Hardware budget, measured

From `/machine/system_info` and `machine.proc_stats` on four production U1
units (one printing, one paused, two idle/complete):

| Metric | Value |
|---|---|
| SoC | Rockchip RK3562, quad Cortex-A53, aarch64 |
| Total RAM | 984,740 kB (~961 MB) |
| RAM used while printing | ~375 MB (~587 MB available) |
| RAM used idle/paused | ~381–474 MB (~487–580 MB available) |
| Storage | ~26 GB eMMC |

The community extended firmware's camera stack (v4l2-mpp) is the reference
implementation for this capability:

- H.264 encoding runs in the Rockchip MPP/VPU hardware, zero-copy from V4L2;
  the Cortex-A53 cores do not software-encode.
- The stack *replaces* the stock camera daemon rather than stacking on top of
  it, and its streaming processes are small native services (tens of MB).
- Presets keep 1080p (required by Snapmaker's own AI detection) at
  5/15/25/30 fps; RTSP on `rtsp://<printer>:8554/stream`, WebRTC for browsers.

Against the measured budget, even a conservative 50–100 MB streaming stack
leaves >400 MB free during a print. RAM is not the constraint.

## Does streaming endanger complex G-code processing?

No memory competition of consequence:

- Klippy's `virtual_sdcard` streams G-code from eMMC; a print never loads the
  file into RAM, regardless of file size or geometric complexity. Planner
  look-ahead is bounded by move count, not file size.
- Moonraker's metadata extraction at upload time is a transient CPU/RAM cost
  that ends before the print starts.
- The stream adds steady-state load only in the camera/encoder processes,
  which are independent of the Klipper host process and its real-time MCU
  scheduling (the host already runs Moonraker, nginx, the web UI, and the
  stock camera daemon concurrently).

The real risk is aggregate CPU: in the samples above, one core already peaks
at 76–90 % (stock camera/AI snapshot work). Mitigations: default to 1080p15
(AI detection samples frames; it does not need 30 fps), keep encoding in the
VPU, and gate the pilot on CPU and print-quality criteria below.

## Proposed pilot (requires separate owner approval before any step)

1. Pick one idle, non-production U1. Install the community extended firmware
   `.bin` via the printer's own local-update path (USB/FAT32), camera service
   set to the hardware-accelerated stack at 1080p15, RTSP enabled.
2. On the farm server, receive `rtsp://<printer>:8554/stream` with go2rtc;
   sample frames for the AI pipeline; keep the existing JPEG path untouched
   as fallback.
3. Print a large, complex G-code (multi-hour, high move density) while
   streaming. Record `machine.proc_stats` (RAM/CPU), stream fps/bitrate, and
   print integrity signals (Klipper resends, "timer too close", MCU load,
   visible quality) against a stock-firmware control print.
4. Success criteria: ≥15 fps sustained, available RAM >250 MB throughout, no
   print-timing regressions, stream bitrate ≤2 Mbps.
5. Rollback: reflash the stock `.bin` through the same local-update path and
   confirm stock camera behavior; no farm-side change to revert (RTSP receive
   is additive).

## Non-goals and boundaries

- No installation, flashing, or printer-side change is authorized by this PR.
- Farm application code (ForjaFarm) intentionally contains no firmware
  integration; its side of this proposal is only "receive RTSP if a stream
  exists", a separate change with its own review.
- Custom firmware carries the vendor's documented warranty caveat: damage
  attributable to custom firmware is not covered. The pilot unit choice must
  weigh that explicitly.
- A/B firmware slots and the stock local-update path are the recovery story;
  both are exercised by the pilot's rollback step before any wider rollout is
  even discussed.

## Alternatives considered

- **Keep optimized JPEG polling** (already done): 3.7 fps delivered, ~5 fps
  ceiling, poor motion signal, high Wi-Fi cost per frame. Insufficient for AI
  surveillance beyond presence/progress checks.
- **External IP camera per printer**: extra hardware and mounting, unsynced
  with print state, and does not reuse the calibrated internal view the
  vendor AI expects.
- **USB camera on the extended stack**: supported by the same firmware and a
  reasonable fallback if the internal camera underperforms, at the cost of a
  second viewpoint to calibrate.
