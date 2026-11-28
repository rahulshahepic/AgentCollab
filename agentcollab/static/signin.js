// Sign-in and invitation emails carry the one-time code in the URL fragment,
// which browsers never send to the server. Move it into the form and drop it
// from the address bar; without JavaScript the person pastes the code instead.
(function () {
    var match = /(?:^#|&)code=([A-Za-z0-9_-]{43})(?:&|$)/.exec(window.location.hash);
    if (!match) return;
    var field = document.getElementById("code");
    if (field) field.value = match[1];
    history.replaceState(null, "", window.location.pathname + window.location.search);
    // No automatic submit: link scanners that run scripts must not spend the code.
    if (field) field.focus();
})();
