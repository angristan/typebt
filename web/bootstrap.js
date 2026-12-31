'use strict';
// Run before parsing the rest of the document.
function takeFragment(){
  const fragment = location.hash;
  if (!fragment) return;
  history.replaceState(null, '', location.pathname + location.search);
  const token = new URLSearchParams(fragment.slice(1)).get('token');
  if (token !== null) {
    try {
      sessionStorage.removeItem('typebt.token');
      if (/^[\da-f]{64}$/i.test(token)) sessionStorage.setItem('typebt.token', token);
    } catch { /* The connection form reports unavailable storage. */ }
    return true;
  }
}
takeFragment();
