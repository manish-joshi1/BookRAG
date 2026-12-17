import os, sys, json, py_compile
root = os.getcwd()
a = os.path.join(root, "app", "auth.py")
if not os.path.isfile(a):
    sys.exit("Run this inside the BookRAG folder.")
AUTH_ADD = r'''

# ---------- admin: read-only view of other users' chats ----------
@router.get("/admin/users/{user_id}/chats")
async def admin_user_chats(user_id: int, admin=Depends(admin_user)):
    rows = await asyncio.to_thread(sql, "SELECT id, title FROM chats WHERE user_id = :u ORDER BY updated_at DESC LIMIT 200", {"u": user_id})
    return [{"id": r[0], "title": r[1]} for r in rows]


@router.get("/admin/chats/{chat_id}/messages")
async def admin_chat_messages(chat_id: int, admin=Depends(admin_user)):
    logger.info("Admin '%s' viewed chat %s", admin["username"], chat_id)
    rows = await asyncio.to_thread(sql, "SELECT role, content, citations FROM messages WHERE chat_id = :c ORDER BY id", {"c": chat_id})
    return {"messages": [{"role": r[0], "content": r[1], "citations": r[2] or []} for r in rows], "pending": False, "partial": ""}
'''
if "admin_user_chats" not in open(a).read():
    open(a, "a").write(AUTH_ADD)
py_compile.compile(a, doraise=True)
OLD = "  clearInterval(pollTimer);\n  $('send').disabled = false;\n}\nfunction newChatView()"
NEW = "  clearInterval(pollTimer);\n  setReadOnly(false);\n}\nfunction newChatView()"
USERS = r'''async function refreshUsers() {
  try {
    const users = await api('/admin/users');
    $('users').replaceChildren(...users.filter(u => u.id !== me.id).map(u => {
      const li = el('li');
      const row = el('div');
      row.style.cssText = 'display:flex;gap:6px;align-items:center';
      const name = el('button', u.username + (u.is_admin ? ' (admin)' : ''), 'ghost');
      name.style.cssText = 'flex:1;text-align:left;padding:0 8px';
      name.title = 'Show chats of ' + u.username;
      const sub = el('ul', '', 'items chats');
      sub.hidden = true;
      name.onclick = async () => {
        sub.hidden = !sub.hidden;
        if (sub.hidden) return;
        try {
          const chats = await api('/admin/users/' + u.id + '/chats');
          sub.replaceChildren(...(chats.length ? chats.map(c => {
            const ci = el('li', c.title);
            ci.onclick = () => viewUserChat(c.id, u.username);
            return ci;
          }) : [el('li', 'No chats yet')]));
        } catch (e) { sub.replaceChildren(el('li', e.message)); }
      };
      const del = el('button', 'Delete', 'ghost');
      del.style.padding = '0 8px';
      del.onclick = async () => {
        if (!confirm('Delete user ' + u.username + ' and all their documents and chats?')) return;
        try { await api('/admin/users/' + u.id, { method: 'DELETE' }); } catch (e) { alert(e.message); }
        refreshUsers();
      };
      row.append(name, del);
      li.append(row, sub);
      return li;
    }));
  } catch {}
}
function setReadOnly(on) { $('q').disabled = on; $('send').disabled = on; $('usedocs').disabled = on; }
async function viewUserChat(id, username) {
  leaveView();
  try {
    const data = await api('/admin/chats/' + id + '/messages');
    chatId = null;
    document.querySelectorAll('#chats li').forEach(li => li.classList.remove('on'));
    paint(data.messages);
    $('chat').prepend(el('div', 'Viewing ' + username + "'s chat (read-only). Click + New chat to go back.", 'msg bot'));
    setReadOnly(true);
  } catch (e) { $('status').textContent = e.message; }
}
'''
src = os.path.expanduser("~/Downloads/bookrag-ui-v7.yaml")
out = os.path.expanduser("~/Downloads/bookrag-ui-v8.yaml")
cm = json.load(open(src))
ui = cm["data"]["index.html"]
if "function viewUserChat(" not in ui:
    if ui.count(OLD) != 1:
        sys.exit("UI PATCH FAILED - run add_bg.py first")
    ui = ui.replace(OLD, NEW)
    i = ui.index("async function refreshUsers() {")
    j = ui.index("$('adduser').onsubmit")
    ui = ui[:i] + USERS + ui[j:]
cm["data"]["index.html"] = ui
json.dump(cm, open(out, "w"), ensure_ascii=False)
print("OK - code patched, UI file written to", out)
