# 심사 담당자 안내문 (App Review notes)

App Store Connect의 App Review Information과 Play Console의 App access에 붙여 넣을 초안입니다. 실제 코드는 그 화면에만 적고 이 파일에는 적지 않습니다. 앱 화면이 정해지면 버튼 이름을 맞춰 고칩니다.

- 심사가 진행되는 동안, 그리고 구글은 앱이 공개된 뒤에도 로그인이 계속 되어야 합니다.
- 올려 볼 예시 문서를 함께 첨부하면 좋습니다. 예: `storage/sample-en-ai-business.docx`

```text
This app translates a document into another language and keeps its original format.

Accounts normally sign in with a passkey, and new accounts are approved by an administrator.
For review we provide one account that signs in with a code instead of a passkey.
It is already approved. The code can be reused, does not expire and works from any location.

How to sign in
1. Enter the user name: app-review
2. Press the sign-in button. A field named "심사용 코드 (Review code)" appears.
3. Enter the review code: [ENTER THE CODE HERE]
4. Press "로그인 (Sign in)".

How to translate a document
1. Choose a document (PDF, Word, Excel, TXT or Markdown, up to 20 MB).
2. Choose the target language, the output format and a translation engine.
3. If the engine is an outside AI company, the app shows which company receives the text and asks for permission first. Nothing is sent if you decline.
4. Start the translation and download the result.

How to delete the account
1. Open "계정 삭제" (Delete account) and enter the user name app-review.
2. Confirm, then enter the review code. Regular users confirm with their passkey instead.
3. The account and all of its documents are deleted. If you sign in again with the same code, a new empty account is created, so you can continue the review.
```
