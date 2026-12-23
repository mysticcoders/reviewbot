-- Wait until the agent in the target block (rex do -b BLOCK) is ready, paste a
-- prompt as one bracketed paste, press Return, and optionally wait for the turn
-- to end.
--
-- Args: text, wait (boolean).
-- The agent is ready when its program status is idle or done. There is no time
-- limit, since it may be asking the user something first (an update, folder
-- trust). With wait, the turn is over when the status goes working or blocked
-- and then settles on idle or done. Handlers are registered before the current
-- status is read, so no change is missed. Exits 0 when finished, 2 when the
-- agent reports an error during the turn (printing "error <message>"), 3 if it
-- exits or its tab closes mid-turn, and 4 if that happens before the prompt.

local args = rex.args
local block = rex.block_id
local sent = false
local started = false

local function settled(state) return state == "idle" or state == "done" end

local function call(method, params)
  params.session_id, params.block_id = rex.session_id, block
  local result, err = rex.call(method, params)
  if err ~= nil then error(err, 0) end
  return result
end

local function send()
  sent = true
  call("block.event", { event = { type = "paste", payload = { text = args.text } } })
  rex.sleep(0.3)
  call("block.event", { event = { type = "key", payload = { key = "enter" } } })
  if not args.wait then rex.stop(0) end
end

local function gone() rex.stop(sent and 3 or 4) end

rex.on("terminal.program_status_changed", function(ctx, ev)
  if ctx.block_id ~= block or (ev.id or "") ~= "" or ev.record == nil then return end
  local state = ev.record.state
  if not sent then
    if settled(state) then send() end
  elseif state == "error" then
    print("error " .. tostring(ev.record.msg or ""))
    io.stdout:flush()
    rex.stop(2)
  elseif state == "working" or state == "blocked" then
    started = true
  elseif settled(state) and started then
    rex.stop(0)
  end
end)

rex.on("terminal.child_exited", function(ctx)
  if ctx.block_id == block then gone() end
end)

rex.on("block_closed", function(ctx, ev)
  if (ev.block_id or ctx.block_id) == block then gone() end
end)

if call("block.method", { method = "process" }).last_exit ~= nil then
  gone()
else
  for _, record in ipairs(call("block.method", { method = "program_status" }).records or {}) do
    if (record.id or "") == "" and settled(record.state) and not sent then send() end
  end
end
