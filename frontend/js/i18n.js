/** Minimal i18n: flat key → text packs served by /api/i18n/<lang>; live switching without reload. */

let pack = {};
let fallback = {};
let current = "zh-CN";
const listeners = [];

async function fetchPack(lang) {
  const res = await fetch(`/api/i18n/${lang}`, { cache: "no-store" });
  if (!res.ok) throw new Error(`i18n ${lang}: ${res.status}`);
  return res.json();
}

export async function setLanguage(lang) {
  const [p, fb] = await Promise.all([fetchPack(lang), Object.keys(fallback).length ? fallback : fetchPack("en-US")]);
  pack = p;
  fallback = fb;
  current = lang;
  document.documentElement.lang = lang;
  applyI18n(document);
  listeners.forEach((cb) => cb(lang));
}

export function onLanguageChange(cb) {
  listeners.push(cb);
}

export function lang() {
  return current;
}

export function t(key, params = {}) {
  let s = pack[key] ?? fallback[key] ?? key;
  for (const [k, v] of Object.entries(params || {})) {
    s = s.split(`{${k}}`).join(String(v));
  }
  return s;
}

export function applyI18n(root) {
  root.querySelectorAll("[data-i18n]").forEach((el) => {
    el.textContent = t(el.getAttribute("data-i18n"));
  });
  root.querySelectorAll("[data-i18n-html]").forEach((el) => {
    el.innerHTML = t(el.getAttribute("data-i18n-html"));
  });
  root.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
    el.setAttribute("placeholder", t(el.getAttribute("data-i18n-placeholder")));
  });
  root.querySelectorAll("[data-i18n-title]").forEach((el) => {
    el.setAttribute("title", t(el.getAttribute("data-i18n-title")));
  });
  document.title = t("app.window_title");
}
