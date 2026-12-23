-- Open a labeled review tab running an agent, and return without waiting for it.
--
-- Args: label, cwd, command (program and arguments).
-- Prints "block <id>" once the tab exists. The agent may still be starting, or
-- asking the user something; prompt.lua waits for it to be ready.
--
-- The tab closes when the agent exits, the Rex default for shell blocks. Rex
-- keeps it open after a quick failure so startup errors stay readable.

local args = rex.args

local window, err = rex.session.new_window{
  window_label = args.label,
  layout = rex.layout.block{
    flavor = "com.superlogical.terminal.shell",
    options = {
      command = args.command,
      cwd = args.cwd,
    },
  },
}
if err ~= nil then error(err, 0) end
print("block " .. window.block_ids[1])
