'use strict';

const $ = selector => document.querySelector(selector);
const $$ = selector => [...document.querySelectorAll(selector)];
const glyphs = {
  more:'M5 12h1m6 0h1m6 0h1',
  all:'M3 5h18v6H3z M3 15h18v5H3z M6 8h1 M6 17.5h1',
  up:'M12 20V4m-7 7 7-7 7 7', down:'M12 4v16m-7-7 7 7 7-7',
  verify:'M3.3 14.5A9 9 0 0 0 19 18 M21 14a9 9 0 0 0-13-10 M4.5 6.5 3 10m5 2 3 3 5-6',
  pause:'M8 5v14m8-14v14',play:'M6 4v16l13-8z',
  alert:'M10.3 4a2 2 0 0 1 3.4 0l8 13.5A1.7 1.7 0 0 1 20 20H4a1.7 1.7 0 0 1-1.7-2.5zM12 9v4m0 3h.01',
  folder:'M3 6a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z',
  disc:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Zm-7 0a2 2 0 1 1-4 0 2 2 0 0 1 4 0ZM6.5 11Q7 7.5 11 6.5M13 17.5q4-1 4.5-4.5',
  movie:'M3 5h18v14H3zM10 9l5 3-5 3z',file:'M5 3h9l5 5v13H5z M13 3v6h6M9 13h6m-6 4h4',
  map:'M3 6l6-3 6 3 6-3v15l-6 3-6-3-6 3zM9 3v15m6-12v15',
  label:'M3 4h9l9 9-8 8-10-10zM8 9a1 1 0 1 0 0-2 1 1 0 0 0 0 2',
  search:'M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0Zm-2.2 5.3L21 21',
  moon:'M20 15a9 9 0 1 1-11-11 9 9 0 0 0 11 11z',
  sun:'M17 12a5 5 0 1 1-10 0 5 5 0 0 1 10 0ZM12 1v2m0 18v2M1 12h2m18 0h2M4 4l1.5 1.5m13 13L20 20M4 20l1.5-1.5m13-13L20 4',
  plus:'M4 12h16M12 4v16',cross:'m6 6 12 12M6 18 18 6',right:'M4 12h16m-6-6 6 6-6 6',
  back:'M20 12H4m6-6-6 6 6 6',menu:'M3 5h18M3 12h18M3 19h18',
  flask:'M8 3h8m-7 0v7L4 18q-1 3 2 3h12q3 0 2-3l-5-8V3M7 14h10',
  chevron:'M9 6l6 6-6 6',check:'M4 12l5 5L20 6',
  sort:'M8 9l4-4 4 4m-8 6 4 4 4-4'
};
const icon=(key,s=17)=>`<svg width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="${key==='pause'?3:1.75}" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${glyphs[key]}"/></svg>`;
for(const e of $$('[data-icon]')) e.innerHTML=icon(e.dataset.icon);
