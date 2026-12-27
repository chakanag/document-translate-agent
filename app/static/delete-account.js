const form = document.getElementById("deleteForm");
const usernameInput = document.getElementById("username");
const deleteBtn = document.getElementById("deleteBtn");
const msg = document.getElementById("msg");
const reviewCodeField = document.getElementById("reviewCodeField");
const reviewCode = document.getElementById("reviewCode");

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
  if (!res.ok) throw Object.assign(new Error(body.error || "계정을 삭제하지 못했습니다"), { codeRequired: body.codeRequired });
  return body;
}

// 로그인한 상태면 사용자 이름을 채워 준다. 로그인하지 않아도 삭제할 수 있다.
fetch("/api/auth/me")
  .then((res) => (res.ok ? res.json() : null))
  .then((data) => { if (data && !usernameInput.value) usernameInput.value = data.user.username; })
  .catch(() => {});

// 심사용 계정은 패스키 대신 코드로 확인한다. 서버가 codeRequired로 알려 줄 때만 칸을 보여 준다.
function showReviewCode(show) {
  reviewCodeField.hidden = !show;
  reviewCode.value = "";
  deleteBtn.textContent = show ? "계정 삭제 (Delete account)" : "패스키로 확인하고 계정 삭제";
}

usernameInput.addEventListener("input", () => {
  if (!reviewCodeField.hidden) showReviewCode(false);
});

function showDeleted() {
  form.hidden = true;
  form.insertAdjacentElement("afterend", msg);
  setMsg("계정과 올린 문서를 모두 삭제했습니다.");
  document.getElementById("back").href = "/static/auth.html";
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const username = usernameInput.value.trim();
  // 코드 칸이 보이면 이미 한 번 확인한 뒤다.
  if (reviewCodeField.hidden && !confirm(`'${username}' 계정과 올린 문서를 모두 삭제할까요? 되돌릴 수 없습니다.`)) return;

  deleteBtn.disabled = true;
  setMsg(reviewCodeField.hidden ? "패스키로 본인을 확인해 주세요." : "");
  try {
    if (!reviewCodeField.hidden) {
      await post("/api/auth/review/delete", { username, code: reviewCode.value });
      showDeleted();
      return;
    }
    const options = await post("/api/auth/delete/begin", { username });
    if (!window.PublicKeyCredential) {
      throw new Error("이 브라우저는 패스키를 지원하지 않습니다. 최신 Chrome이나 Safari에서 열어 주세요.");
    }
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
    showDeleted();
  } catch (err) {
    if (err.codeRequired) {
      showReviewCode(true);
      setMsg(err.message);
      deleteBtn.disabled = false;
      reviewCode.focus();
      return;
    }
    setMsg(err.name === "NotAllowedError" ? "패스키 확인이 취소되었습니다. 삭제된 것은 없습니다." : err.message, true);
    deleteBtn.disabled = false;
  }
});
