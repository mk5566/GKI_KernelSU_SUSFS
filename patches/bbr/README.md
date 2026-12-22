# Google BBRv3 on the frozen android13-5.15 KMI

Origin: [Google's official BBRv3 source](https://github.com/google/bbr/blob/90210de4b779d40496dee0b89081780eeddf2a60/net/ipv4/tcp_bbr.c).
The existing 5.15 backport retains the Google model/parameters, adapts callback
signatures and random/PLB APIs, removes newer BPF kfunc registration, and
registers v3 as `bbr3` beside stock BBRv1 `bbr`.

Do not copy Google's newer-kernel TCP structures over the frozen Android KMI.
The backport stores v3 state outside the 104-byte `icsk_ca_priv` area and uses
Android genksyms guards for shared structures. The build verifies all frozen
export CRCs against the matching Google-certified release, rather than
assuming these guards suffice.

`0002-bbrv1-allocation-fallback.patch` fixes the original backport's unchecked
allocation-failure path. If `kzalloc(GFP_ATOMIC)` fails, initialization switches
the socket's operations to built-in BBRv1 and initializes inline BBRv1 state.
Both algorithms must be built in; the Kconfig dependency enforces this.
Successful allocations are freed on release. No congestion callback is left
pointing at missing v3 state.

`0003-plb-pernet-initialization.patch` registers PLB before TCP and initializes
its parameters in PLB's own namespace callback, after pernet core allocates
the context. The original backport read an unallocated generic namespace
slot from TCP's earlier callback. PLB registration now precedes TCP for the
initial namespace and all later namespaces; lookups before registration
return NULL.

The `net/ipv4/sysctl_net_ipv4.c` hunk of `0001` was context-rebased for
`android13-5.15-2026-12_r2`, which adds `static int tcp_min_rcvbuf` between its
anchors. Only context lines changed; the BBRv3/PLB additions are identical.

## Open: hidden type changes are not proven KMI-compatible

`0001` hides parts of its type changes from CRC generation with `__GENKSYMS__`, so
a passing certified CRC check cannot judge them. Before calling a build
KMI-compatible, inspect the built types and their real vendor consumers:

| Area | What the patch preserves | What remains to establish |
| --- | --- | --- |
| `tcp_sock` bitfield | Reuses unused bits in the same apparent storage unit | Target-compiler layout, and consumers of the formerly unused bits |
| `tcp_skb_cb.tx` | Two unions keep 64-bit slots | 64-bit timestamps now overlap 32-bit timestamps plus CE/loss metadata; equal size is not equal meaning |
| `rate_sample` | Existing prefix | Appended fields change object size and producer/callback assumptions |
| `tcp_bbr_info` / `tcp_cc_info` | Earlier diagnostic fields | Diagnostic object size, UAPI handling and embedded union size |
| `icsk_ca_priv` | The 104-byte area | Heap ownership, fallback/free paths and callbacks |

`0001` is not an isolated congestion module: it also changes shared TCP headers,
ECN, TLP, rate accounting, diagnostics and sysctls. When rebasing it, review lost,
delivered and CE accounting, TSO splitting, retransmission, ECN negotiation, route
metrics and namespace lifetime against the exact target tree. Each BBRv3 socket
costs one heap allocation and one pointer indirection.

The loss-notification hook casts the private data to BBRv3 state only when the
algorithm's name is exactly `bbr3`. The kernel rejects duplicate algorithm names, so
this is unique. The original backport compared only the first four characters, which
would have misread the state of any other algorithm named `bbr3*`.

Not tested here: allocation-failure injection in a running kernel, and namespace
create/destroy error paths. PLB starts disabled; do not enable it as a general
mobile throughput tweak. Google publishes BBRv3 for research and testing, not as a
universal performance guarantee.
