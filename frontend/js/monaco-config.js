/* Monaco Editor configuration — served same-origin to satisfy CSP.
   Sets the AMD loader base URL for local assets. Monaco resolves
   language workers relative to baseUrl automatically. */
window.MonacoEnvironment = {
  baseUrl: '/static/monaco/',
};
window.require = window.require || {};
window.require.config = window.require.config || {};
window.require.config({ paths: { vs: '/static/monaco/vs' } });
