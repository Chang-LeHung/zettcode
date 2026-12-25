// Imported first by a test that needs a browser: DOMPurify reads `window` when it is loaded.
import { JSDOM } from "jsdom";

const dom = new JSDOM("", { url: "http://localhost/" });
Object.assign(globalThis, {
  window: dom.window,
  document: dom.window.document,
  localStorage: dom.window.localStorage,
  location: dom.window.location,
  // Vue's v-model checks the element's root node with these constructors, which Node does not define.
  Document: dom.window.Document,
  ShadowRoot: dom.window.ShadowRoot,
});
