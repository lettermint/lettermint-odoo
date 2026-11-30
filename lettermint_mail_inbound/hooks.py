def uninstall_hook(env):
    env["lettermint.connection"]._uninstall_inbound()
