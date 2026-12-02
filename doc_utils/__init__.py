from . import deprecated_properties, load_code_from_file, telemetry_catalogue


def define_env(env):
    load_code_from_file.define_env(env)
    deprecated_properties.define_env(env)
    telemetry_catalogue.define_env(env)
