(() => {
  function addLogin() {
    if (location.pathname !== '/signin') return;
    const query = new URLSearchParams(location.search);
    if (query.get('showLogin') === 'true') return;
    const form = document.querySelector('[data-test-id="signin-form"] [data-test-id="auth-form"]');
    const submit = form?.querySelector('[data-test-id="form-submit-button"]');
    if (!submit || document.getElementById('owner-sso')) return;

    const button = document.createElement('button');
    button.id = 'owner-sso';
    button.type = 'button';
    button.className = submit.className;
    button.textContent = 'Sign in with Google';
    button.style.cssText = 'width:100%;margin-bottom:16px';
    button.onclick = () => location.assign('/auth/oidc/login');
    const fields = form.querySelector('[class*="_inputsContainer_"]');
    if (fields) fields.before(button);
    else form.prepend(button);

    if (query.has('ownerLoginError')) {
      const error = document.createElement('p');
      error.setAttribute('role', 'alert');
      error.textContent = 'Google sign-in failed. Check your account or use email and password.';
      button.before(error);
    }
  }

  function watch() {
    const observer = new MutationObserver(addLogin);
    function sync() {
      observer.disconnect();
      if (location.pathname !== '/signin') return;
      observer.observe(document.body, { childList: true, subtree: true });
      addLogin();
    }
    if (window.navigation) {
      window.navigation.addEventListener('currententrychange', sync);
      sync();
    } else {
      observer.observe(document.body, { childList: true, subtree: true });
      addLogin();
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', watch);
  else watch();
})();
