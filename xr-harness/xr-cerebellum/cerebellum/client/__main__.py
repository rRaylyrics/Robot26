"""Start an API-only client: python -m client serve --host 127.0.0.1 --port 5006."""
import argparse
import os


def main(argv=None):
    parser = argparse.ArgumentParser(description='Resident client, with an optional HTTP API')
    commands = parser.add_subparsers(dest='command', required=True)
    serve = commands.add_parser('serve', help='serve the client API independently of the WebUI')
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--port', type=int, default=int(os.environ.get('CEREBELLUM_PORT', '5006')))
    serve.add_argument('--web-dist', help='opt into serving a built WebUI directory')
    args = parser.parse_args(argv)
    from ._paths import configure_imports
    configure_imports()
    from config_template import initialize_default_config
    initialize_default_config()
    from . import runtime
    # Explicit API-only startup must not pick up a mounted legacy web-dist.
    runtime.WEB_DIST = args.web_dist or ''
    runtime.WEB_DIST_FALLBACKS = ()
    from .http_api import main as serve_api
    serve_api(args.host, args.port)


if __name__ == '__main__':
    main()
