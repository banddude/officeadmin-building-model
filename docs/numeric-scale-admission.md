# Numeric scale admission

Printed-scale detection retains invalid matched arithmetic as a distinct
`scale_invalid` diagnostic. A zero denominator, zero or negative scale, or
non-finite converted length is not a valid calibration and cannot be rescued
by another printed candidate on the same drawing. An explicit local NTS label
blocks automatic inheritance; a conflicting printed scale requires an explicit
override. The detector may still use valid candidates to size provisional
region searches, but final scale resolution and the public printed-sheet scale
helper refuse invalid or conflicting evidence. This does not validate other
unparsed scale formats or claim real-project acceptance.

Dimension extraction also refuses non-finite or malformed matched numeric
lengths rather than throwing an arithmetic exception. Existing explicit
overrides and normal scale provenance remain unchanged.
