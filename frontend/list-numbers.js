// Running numbers (1, 2, 3 ...) for every list of the site. Mark a container with
// data-numbered="list" (rows or cards), "cards" (picture grid) or put the
// attribute "table" on a <table>. CSS counters, so re-rendered, filtered or
// removed rows are renumbered without any script.
// The number is a quiet grey figure in its own narrow column, level with a short row and with
// the first line of a tall card. A list or table with a single entry shows none. Rows without a
// box of their own set --number-start: 0rem on the container, so the number lines up with the
// heading. Cards with a header bar (orders) put the number inside it: data-number-inline on the
// container and an empty <span data-item-number> where the number belongs.
// Official forms (EÜR, EKS, USt) keep their own line numbers and are not marked.
(function () {
    const style = document.createElement("style");
    style.id = "list-numbers-style";
    style.textContent = `
[data-numbered="list"], [data-numbered="cards"] { counter-reset: item; }
[data-numbered="list"] > :not(p):not(.no-number), [data-numbered="cards"] > :not(p):not(.no-number) { counter-increment: item; position: relative; }
[data-numbered="list"]:not([data-number-inline]) > :not(p):not(.no-number):not(:only-child) { padding-inline-start: calc(var(--number-start, .75rem) + 1.75rem) !important; }
[data-numbered="list"]:not([data-number-inline]) > :not(p):not(.no-number):not(:only-child)::before {
    content: counter(item); position: absolute; top: 0; bottom: 0; max-height: 3.5rem; inset-inline-start: var(--number-start, .75rem);
    display: flex; align-items: center; font-size: .8125rem; line-height: 1; font-weight: 500;
    font-variant-numeric: tabular-nums; color: #64748b; pointer-events: none; }
[data-item-number]::before { content: counter(item); margin-inline-end: .75rem; font-size: .8125rem; font-weight: 500; font-variant-numeric: tabular-nums; color: #64748b; }
[data-numbered="list"] > :only-child [data-item-number] { display: none; }
[data-numbered="cards"] > :not(p):not(.no-number):not(:only-child)::before {
    content: counter(item); position: absolute; z-index: 1; top: .5rem; inset-inline-start: .5rem; padding: .25rem .4rem;
    font-size: .75rem; line-height: 1; font-weight: 500; font-variant-numeric: tabular-nums; color: #475569;
    background: rgba(255, 255, 255, .9); border-radius: .375rem; }
table[data-numbered="table"] { counter-reset: row; }
table[data-numbered="table"] > thead > tr::before, table[data-numbered="table"] > tbody > tr::before {
    display: table-cell; vertical-align: middle; padding: .5rem .75rem; width: 1%; white-space: nowrap; text-align: start;
    font-size: .8125rem; font-weight: 500; font-variant-numeric: tabular-nums; color: #64748b; }
table[data-numbered="table"] > thead > tr::before { content: "#"; }
table[data-numbered="table"] > tbody > tr::before { counter-increment: row; content: counter(row); }
table[data-numbered="table"] > tbody > tr:has(> th)::before { counter-increment: none; content: "#"; }
table[data-numbered="table"] > tbody > tr:has(> td[colspan])::before { counter-increment: none; content: ""; }
table[data-numbered="table"]:not(:has(> tfoot)):not(:has(> tbody > tr:nth-child(2))) > * > tr::before { display: none; }
`;
    document.head.appendChild(style);
})();
