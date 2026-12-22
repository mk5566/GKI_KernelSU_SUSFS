# Power and scheduling tweaks

None of these changes a public type, prototype or export. No gain has been measured
on the device, so treat each benefit as a hypothesis.

- **`avoid_extra_s2idle_wake_attempts.patch`** wakes from s2idle only on the relevant
  transition instead of repeatedly. Confirm with suspend/wakeup traces.
- **`minimise_wakeup_time.patch`** clamps a negative alarmtimer wake duration to zero.
  Cover expired, zero and future deadlines when testing.
- **`clear_page_16bytes_align.patch`** aligns `clear_page` to 16 bytes. It may be
  redundant with the certified toolchain's alignment; check the disassembly.
- **`adjust_cpu_scan_order.patch`** starts the wrapped idle-CPU scan after the target
  already considered. The effect on locality and asymmetric CPUs depends on the
  workload.
