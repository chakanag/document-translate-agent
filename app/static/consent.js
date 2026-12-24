// ── 외부 AI 전송 동의 ─────────────────────────────────────────────────
const consentDialog = document.getElementById("consentDialog");
const consentTitle  = document.getElementById("consentTitle");
const consentIntro  = document.getElementById("consentIntro");
const consentList   = document.getElementById("consentList");
const consentNote   = document.getElementById("consentNote");
const consentError  = document.getElementById("consentError");
const consentAgree  = document.getElementById("consentAgree");
const consentCancel = document.getElementById("consentCancel");

async function consentRequest(path, options) {
  const res  = await fetch(path, options);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "동의 정보를 처리하지 못했습니다");
  return data;
}

async function loadRecipients() {
  return (await consentRequest("/api/consents")).recipients;
}

// 받는 회사 한 곳의 안내 카드
function recipientCard(recipient) {
  const card = document.createElement("section");
  card.className = "consent-card";
  const name = document.createElement("h3");
  name.textContent = `${recipient.name} (${recipient.service})`;
  card.appendChild(name);
  const rows = [
    ["보내는 내용", recipient.items],
    ["목적", recipient.purpose],
    ["보내는 때", "번역을 시작할 때마다 암호화된 통신으로 전송"],
    ["이전 국가", recipient.country],
    ["보관 기간", recipient.retention],
    ["연락처", recipient.contact],
  ];
  const list = document.createElement("dl");
  for (const [label, value] of rows) {
    if (!value) continue;
    const dt = document.createElement("dt");
    const dd = document.createElement("dd");
    dt.textContent = label;
    dd.textContent = value;
    list.append(dt, dd);
  }
  card.appendChild(list);
  return card;
}

function openConsentDialog({ title, intro, note, cancelLabel, canAgree }) {
  consentTitle.textContent  = title;
  consentIntro.textContent  = intro;
  consentNote.textContent   = note;
  consentError.textContent  = "";
  consentCancel.textContent = cancelLabel;
  consentAgree.hidden       = !canAgree;
  consentAgree.disabled     = false;
  consentList.innerHTML     = "";
}

// 필요한 동의가 모두 있으면 true. 없으면 물어보고 동의했을 때만 true.
async function ensureConsent(aiProvider, fileName, ocrEngine) {
  const isPdf  = fileName.toLowerCase().endsWith(".pdf");
  const needed = (await loadRecipients()).filter((r) =>
    !r.agreed && (r.providers.includes(aiProvider) || (isPdf && r.ocrEngines.includes(ocrEngine))));
  if (!needed.length) return true;

  openConsentDialog({
    title: "문서를 외부 회사로 보내도 될까요?",
    intro: "선택한 방식으로 번역하려면 아래 회사로 문서 내용을 보내야 합니다.",
    note: "사용자 이름, 이메일, 파일 이름은 보내지 않습니다. 문서 안에 적힌 개인정보는 함께 전송됩니다. " +
          "동의하지 않으면 이 방식으로 번역할 수 없습니다. 동의는 화면 위의 'AI 전송 동의'에서 언제든 철회할 수 있습니다.",
    cancelLabel: "동의 안 함",
    canAgree: true,
  });
  needed.forEach((r) => consentList.appendChild(recipientCard(r)));

  return new Promise((resolve) => {
    let agreed = false;
    consentAgree.onclick = async () => {
      consentAgree.disabled = true;
      consentError.textContent = "";
      try {
        await consentRequest("/api/consents", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ consents: needed.map((r) => ({ id: r.id, version: r.version })) }),
        });
        agreed = true;
        consentDialog.close();
      } catch (err) {
        consentError.textContent = err.message;
        consentAgree.disabled = false;
      }
    };
    // 버튼, Esc 어느 쪽으로 닫아도 여기로 온다
    consentDialog.addEventListener("close", () => resolve(agreed), { once: true });
    consentDialog.showModal();
  });
}

// 동의한 회사 확인과 철회
async function openConsentSettings() {
  openConsentDialog({
    title: "AI 전송 동의",
    intro: "",
    note: "철회하면 그 회사로는 더 이상 문서를 보내지 않습니다. 이미 보낸 내용은 되돌릴 수 없습니다.",
    cancelLabel: "닫기",
    canAgree: false,
  });
  consentDialog.showModal();
  const render = (recipients) => {
    const agreed = recipients.filter((r) => r.agreed);
    consentIntro.textContent = agreed.length
      ? "문서를 보내는 데 동의한 회사입니다."
      : "동의한 회사가 없습니다. 번역을 시작할 때 필요한 회사만 여쭤봅니다.";
    consentList.innerHTML = "";
    agreed.forEach((r) => {
      const card   = recipientCard(r);
      const button = document.createElement("button");
      button.type        = "button";
      button.className   = "consent-secondary";
      button.textContent = "동의 철회";
      button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          await consentRequest(`/api/consents/${r.id}`, { method: "DELETE" });
          render(await loadRecipients());
        } catch (err) {
          consentError.textContent = err.message;
          button.disabled = false;
        }
      });
      card.appendChild(button);
      consentList.appendChild(card);
    });
  };
  try {
    render(await loadRecipients());
  } catch (err) {
    consentError.textContent = err.message;
  }
}

consentCancel.addEventListener("click", () => consentDialog.close());
document.getElementById("consentBtn").addEventListener("click", openConsentSettings);
