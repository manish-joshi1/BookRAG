import os, sys, json, py_compile
root = os.getcwd()
a = os.path.join(root, "app", "auth.py")
if not os.path.isfile(a):
    sys.exit("Run this inside the BookRAG folder.")
AUTH_ADD = r'''

@router.delete("/admin/chats/{chat_id}")
async def admin_delete_chat(chat_id: int, admin=Depends(admin_user)):
    n = await asyncio.to_thread(sql, "DELETE FROM chats WHERE id = :c", {"c": chat_id})
    if not n:
        raise HTTPException(404, "Chat not found")
    logger.info("Admin '%s' deleted chat %s", admin["username"], chat_id)
    return {"ok": True}
'''
if "admin_delete_chat" not in open(a).read():
    open(a, "a").write(AUTH_ADD)
py_compile.compile(a, doraise=True)
OLD1 = r'''            const ci = el('li', c.title);
            ci.onclick = () => viewUserChat(c.id, u.username);
            return ci;
'''
NEW1 = r'''            const ci = el('li');
            ci.append(el('span', c.title));
            const x = el('button', '✕', 'x');
            x.title = 'Delete this chat';
            x.onclick = async ev => {
              ev.stopPropagation();
              if (!confirm('Delete ' + u.username + "'s chat: " + c.title + '?')) return;
              try { await api('/admin/chats/' + c.id, { method: 'DELETE' }); } catch (e) { alert(e.message); return; }
              ci.remove();
              if (adminViewId === c.id && $('q').disabled) newChatView();
            };
            ci.append(x);
            ci.onclick = () => viewUserChat(c.id, u.username);
            return ci;
'''
OLD2 = r'''async function viewUserChat(id, username) {
  leaveView();
'''
NEW2 = r'''let adminViewId = null;
async function viewUserChat(id, username) {
  leaveView();
  adminViewId = id;
'''
src = os.path.expanduser("~/Downloads/bookrag-ui-v8.yaml")
out = os.path.expanduser("~/Downloads/bookrag-ui-v9.yaml")
cm = json.load(open(src))
ui = cm["data"]["index.html"]
if "adminViewId" not in ui:
    for old, new in ((OLD1, NEW1), (OLD2, NEW2)):
        if ui.count(old) != 1:
            sys.exit("UI PATCH FAILED - run add_adminview.py first")
        ui = ui.replace(old, new)
cm["data"]["index.html"] = ui
json.dump(cm, open(out, "w"), ensure_ascii=False)
print("OK - code patched, UI file written to", out)
