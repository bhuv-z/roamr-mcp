const location = new URL("https://duckduckgo.com/?q=example");
const performance = { timeOrigin: 1 };
const window = { scrollX: 0, scrollY: 0 };
const getComputedStyle = () => ({ display: "inline", visibility: "visible", opacity: "1" });

const external = [
    "https://example.com/images/foo",
    "https://example.com/settings",
    "https://example.com/videos",
    "https://example.com/go/foo",
    "https://example.com/?alteredQuery=example",
];
const ownWrappers = [
    "https://duckduckgo.com/url?q=example",
    "https://duckduckgo.com/l/?uddg=example",
    "https://duckduckgo.com/ck/a?u=example",
];
const ownNavigation = [
    "http://duckduckgo.com/settings",
    "http://duckduckgo.com/images",
    "http://duckduckgo.com/videos",
    "http://duckduckgo.com/go/foo",
    "https://duckduckgo.com/l/?alteredQuery=example",
    "https://duckduckgo.com/about",
];
const anchors = [...ownNavigation, ...external, ...ownWrappers].map((url) => ({
    innerText: "Example title",
    textContent: "Example title",
    parentElement: null,
    getAttribute: (name) => name === "href" ? url : null,
    matches: () => false,
    querySelector: () => null,
    getBoundingClientRect: () => ({ left: 10, right: 110, top: 10, bottom: 30, width: 100, height: 20 }),
    checkVisibility: () => true,
}));
const document = {
    documentElement: { scrollWidth: 800, scrollHeight: 600 },
    body: { scrollWidth: 800, scrollHeight: 600, checkVisibility: () => true },
    // No per-engine result containers: force the fallback on a DDG results page.
    querySelectorAll: (selector) => selector === "a[href]" ? anchors : [],
};
