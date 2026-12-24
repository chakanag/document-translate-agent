const form = document.getElementById("deleteForm");
const usernameInput = document.getElementById("username");
const deleteBtn = document.getElementById("deleteBtn");
const msg = document.getElementById("msg");

function setMsg(text, isError = false) {
  msg.textContent = text;
  msg.className = isError ? "msg error" : "msg";
}

async function post(path, data) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  const body = await res.json();
  if (!res.ok) throw new Error(body.error || "계정을 삭제하지 못했습니다");
  return body;
}

// 로그인한 상태면 사용자 이름을 채워 준다. 로그인하지 않아도 삭제할 수 있다.
fetch("/api/auth/me")
  .then((res) => (res.ok ? res.json() : null))
  .then((data) => { if (data && !usernameInput.value) usernameInput.value = data.user.username; })
  .catch(() => {});

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const username = usernameInput.value.trim();
  if (!window.PublicKeyCredential) {
    setMsg("이 브라우저는 패스키를 지원하지 않습니다. 최신 Chrome이나 Safari에서 열어 주세요.", true);
    return;
  }
  if (!confirm(`'${username}' 계정과 올린 문서를 모두 삭제할까요? 되돌릴 수 없습니다.`)) return;

  deleteBtn.disabled = true;
  setMsg("패스키로 본인을 확인해 주세요.");
  try {
    const options = await post("/api/auth/delete/begin", { username });
    const assertion = await navigator.credentials.get({
      publicKey: {
        ...options,
        challenge: fromB64url(options.challenge),
        allowCredentials: (options.allowCredentials || []).map((c) => ({ ...c, id: fromB64url(c.id) })),
      },
    });
    const r = assertion.response;
    await post("/api/auth/delete/complete", {
      challenge: options.challenge,
      credential: {
        id: assertion.id,
        rawId: b64url(assertion.rawId),
        type: assertion.type,
        response: {
          clientDataJSON: b64url(r.clientDataJSON),
          authenticatorData: b64url(r.authenticatorData),
          signature: b64url(r.signature),
          userHandle: r.userHandle ? b64url(r.userHandle) : null,
        },
      },
    });
    form.hidden = true;
    form.insertAdjacentElement("afterend", msg);
    setMsg("계정과 올린 문서를 모두 삭제했습니다.");
    document.getElementById("back").href = "/static/auth.html";
  } catch (err) {
    setMsg(err.name === "NotAllowedError" ? "패스키 확인이 취소되었습니다. 삭제된 것은 없습니다." : err.message, true);
    deleteBtn.disabled = false;
  }
});
