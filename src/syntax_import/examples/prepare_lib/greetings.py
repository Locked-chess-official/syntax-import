"""Used by hello_prepare.spy: found through the "paths" of its startup config, and set up by its "run"
entry (the dotted name Greeter.setup is looked up one attribute at a time and called)."""


class Greeter:
    greeting = "not set up"

    @staticmethod
    def setup():
        Greeter.greeting = "hello from the startup config"
