# Blender Secure MCP

A local Model Context Protocol server and Blender addon that lets AI assistants build, inspect, light, and render 3D scenes safely. Built purely with Python standard library modules on the server side, so it runs cleanly on Windows, macOS, and Linux without external packages.

This project was created with support from AI tools during design, coding, security review, and documentation.

## Why This Exists

Giving an AI assistant access to Blender makes 3D modeling much faster, but running raw code or unrestricted file operations carries real risks. Blender Secure MCP puts strict boundaries around every command while still giving the assistant 47 focused tools covering geometry, materials, image textures, node graphs, interiors, cameras, lighting, rendering, and automated scene checks.

## Security Model

1. **Loopback networking with mutual authentication**: The Blender addon listens only on localhost (`127.0.0.1`). Every message is framed and authenticated in both directions using HMAC SHA256 backed by a random 256 bit key generated locally on your machine.
2. **Workspace path jail**: Import, export, save, and render tools can only touch files inside your dedicated workspace directory. Directory traversal sequences, symbolic link escapes, and arbitrary system paths are blocked before Blender sees them.
3. **Restricted Python execution**: The `blender_execute_python` tool parses submitted code with the Python AST module before execution and runs inside a limited namespace without filesystem, OS process, network, or dynamic import access.

## Key Features

1. **Scene creation and editing**: Create primitives, build custom meshes directly from vertices and faces, extrude or bevel selected faces with bmesh, run booleans, scatter instances, and generate parametric shapes like lathes, prisms, rounded boxes, tubes, capsules, and stairs.
2. **Spatial placement and auditing**: Arrange objects relative to one another, drop objects onto surfaces, measure exact world space bounding box gaps, and run automated scene audits that catch missing lights, empty camera framing, floating geometry, flipped normals, or unapplied scales.
3. **Materials and node graphs**: Apply over 35 calibrated physical and procedural materials including metals, glass, wood, marble, concrete, brick, and fabric, or search, inspect, and wire shader, world, and geometry node trees directly.
4. **Cameras, lighting, and rendering**: Place orbiting or target framed cameras, apply lighting rigs (`three_point`, `studio`, `outdoor`, `dramatic`, `night`), inspect viewport screenshots from multiple angles, and trigger final renders.
5. **Interiors and image assets**: Build a room shell with thick walls, door and window openings (fitted with frames, glass, sills, and doors), and a ceiling in one call (`blender_create_room`). Turn generated or downloaded images into full PBR materials with correct color spaces and real world tiling (`blender_pbr_material`, `blender_uv_unwrap` with `world_box`), Generated images usually come as a single color image that does not tile: the missing roughness and bump are derived from it, a seamless copy is written (`blender_make_seamless`), and visible repetition is broken up (`anti_tile`). Hang images as framed paintings, posters, and screens (`blender_image_plane`) and push anything against a wall, facing into the room (`blender_place_on_wall`). Place cameras inside the room (`blender_setup_camera` with `inside`) and light it from within (`blender_lighting_preset` with `interior`: ceiling, window, sun, and lamp lights).
6. **Batch execution**: Chain multiple tool calls in a single request to cut down round trips and optionally return a viewport preview right after completion.

## Example: A 100-Floor Skyscraper City

Everything below was modeled, lit, and rendered in Blender through Blender Secure MCP: a 100-floor tower with a lobby, a market, a lounge, and a facade maintenance gondola, standing in a city with streets, parks, people, and planes. The same scene was rendered in day, sunset, and night lighting.

| | |
|---|---|
| ![Aerial view of the city at day, with the 100-floor tower in the center](docs/images/city-aerial-day.jpg) | ![Aerial view of the city at sunset](docs/images/city-aerial-sunset.jpg) |
| **Aerial, day** | **Aerial, sunset** |
| ![The plaza at the foot of the tower at night, with lit windows and street lamps](docs/images/city-plaza-night.jpg) | ![The city seen from the gondola at floor 100 at sunset](docs/images/city-view-floor100-sunset.jpg) |
| **Plaza, night** | **View from the floor 100 gondola, sunset** |
| ![The tower's lobby with reception desk, screens, and seating](docs/images/tower-lobby.jpg) | ![The market inside the tower](docs/images/tower-market.jpg) |
| **Lobby** | **Market** |

## Requirements

1. Python 3.10 or newer
2. Blender 4.0 or 5.x

## Installation

1. Clone this repository to a folder of your choice on your computer.
2. Run the addon installer script so the bridge addon is copied into your Blender user addons directory:

```bash
python install_addon.py
```

3. Open Blender once if you want to verify or toggle the addon under Edit > Preferences > Addons by searching for `Secure MCP Bridge`. You can also let your MCP client launch Blender directly via `blender_launch`, which automatically finds Blender in standard install locations or via the `BLENDER_EXE` environment variable.

## Connecting Your MCP Client

Point your MCP client configuration to `server/blender_mcp_server.py` using standard stdio transport. Replace the example path below with the location where you cloned the repository:

```json
{
  "mcpServers": {
    "blender_secure": {
      "command": "python",
      "args": ["/path/to/repo/server/blender_mcp_server.py"]
    }
  }
}
```

## Running Tests

Run the offline security, path jail, sandbox, and MCP protocol test suite with zero Blender dependency:

```bash
python tests/test_security_and_protocol.py
```

If you have Blender installed locally and want to test the full end to end bridge pipeline, you can run `tests/test_blender_e2e.py`, `tests/test_blender_e2e_v2.py`, `tests/test_blender_e2e_v3.py`, and `tests/test_blender_e2e_v4.py`.

## Project Layout

1. `server/blender_mcp_server.py`: Stdio MCP server exposing all tools and prompts.
2. `server/tool_schemas.py`: Input schemas and metadata for the 47 Blender tools.
3. `server/bridge_client.py`: Authenticated TCP client for communicating with Blender.
4. `server/blender_launcher.py`: Cross platform Blender executable lookup and launcher.
5. `server/wire.py`: Shared framing and HMAC authentication layer.
6. `addon/secure_mcp_bridge/`: Blender addon package containing the TCP server, path jail, AST sandbox, and command handlers.
7. `install_addon.py`: Helper script that installs the addon for the current operating system.
8. `tests/`: Unit security tests and Blender integration tests.
9. `docs/images/`: Example renders shown in this README.
