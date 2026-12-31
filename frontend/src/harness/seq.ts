// Turns and intake announcements are produced by two independent hooks but
// share one column. A monotonic counter is what keeps them in the order they
// actually happened, rather than grouping all of one kind above the other.
let counter = 0
export const nextSeq = () => ++counter
