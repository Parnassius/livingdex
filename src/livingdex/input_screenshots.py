import functools
import itertools
import json
import math
import shutil
from abc import abstractmethod
from contextlib import suppress
from pathlib import Path
from threading import Event

import watchfiles
from PIL import Image, ImageChops, ImageFile

from livingdex.dotnet import PKHeX
from livingdex.game_data import GameData
from livingdex.pkm import PKM


class InputScreenshots:
    def __init__(
        self, base_path: Path, games: dict[str, GameData], stop_event: Event
    ) -> None:
        self.base_path = base_path
        self.input_path = base_path / "input_screenshots"
        self.unnamed_path = self.input_path / "unnamed"

        self.game_icons = GameIcons(base_path, self.input_path, self.unnamed_path)
        self.box_numbers = BoxNumbers(base_path, self.input_path, self.unnamed_path)
        self.box_sprites = BoxSprites(base_path, self.input_path, self.unnamed_path)

        self.games = games

        self.stop_event = stop_event

        self.load_all()
        self.setup_watches()

    def load_all(self) -> None:
        for f in sorted(self.input_path.glob("*.jpg")):
            if self.stop_event.is_set():
                return

            with Image.open(f) as im:
                game_icon = self.game_icons.identify(im, f.stem)
                if game_icon is None:
                    continue

                box_number = self.box_numbers.identify(im, f.stem)
                if box_number is None or not box_number.isdecimal():
                    continue

                game = next(x for x in self.games.values() if x.save_dir == game_icon)
                box_id = int(box_number) - 1
                try:
                    expected = game.expected[box_id]
                except IndexError:
                    expected = []
                box_sprites = self.box_sprites.identify_all(
                    im, game_icon, box_id, expected
                )

            num_boxes = len(game.expected)
            if num_boxes == 1:
                # HOME handles LGPE storage as standard 6x5 boxes
                num_boxes = math.ceil(len(game.expected[0]) / 30)

            if box_id < num_boxes:
                (game.save_path / f"{box_number}.json").write_text(
                    json.dumps(box_sprites), encoding="utf-8"
                )

            if all(box_sprites):
                pass  # f.unlink()

        if self.unnamed_path.is_dir() and not any(self.input_path.glob("*.jpg")):
            shutil.rmtree(self.unnamed_path)

    def setup_watches(self) -> None:
        for changes in watchfiles.watch(
            self.input_path,
            watch_filter=lambda _, x: (
                not Path(x).resolve().is_relative_to(self.unnamed_path)
            ),
            stop_event=self.stop_event,
        ):
            classes: set[BaseSprites] = set()
            for _, file in changes:
                parent_dir = Path(file).parent
                if parent_dir == self.game_icons.sprites_path:
                    classes.add(self.game_icons)
                elif parent_dir == self.box_numbers.sprites_path:
                    classes.add(self.box_numbers)
                elif parent_dir == self.box_sprites.sprites_path:
                    classes.add(self.box_sprites)

            for cls in classes:
                with suppress(AttributeError):
                    delattr(cls, "sprites")
            self.load_all()


class BaseSprites:
    dir_name: str

    sprite_coords: tuple[int, int, int, int]
    sprite_max_distance: int
    sprite_loose_match: bool = True

    def __init__(self, base_path: Path, input_path: Path, unnamed_path: Path) -> None:
        self.base_path = base_path
        self.sprites_path = input_path / self.dir_name
        self.unnamed_sprites_path = unnamed_path / self.dir_name

    def _get_sprite_distance(
        self, im: Image.Image, im2: Image.Image, max_distance: int
    ) -> int | None:
        differences = [ImageChops.difference(im, im2).getdata()]
        if self.sprite_loose_match:
            for trans_x, trans_y in itertools.product([-1, 0, 1], repeat=2):
                if trans_x != 0 or trans_y != 0:
                    differences.append(
                        ImageChops.difference(
                            im,
                            im2.transform(
                                im2.size,
                                Image.Transform.AFFINE,
                                (1, 0, trans_x, 0, 1, trans_y),
                            ),
                        ).getdata()
                    )

        distance = 0
        for pixels in zip(*differences, strict=True):
            distance += min(r // 8 + g // 8 + b // 8 for r, g, b in pixels)
            if distance >= max_distance:
                return None
        return distance


class SingleSprites(BaseSprites):
    @functools.cached_property
    def sprites(self) -> dict[str, ImageFile.ImageFile]:
        sprites = {}
        for f in self.sprites_path.glob("*.png"):
            name = f.stem
            if self._check_sprite_name(name):
                with Image.open(f) as im:
                    im.load()
                    sprites[f.stem] = im
            else:
                f.unlink()

        return sprites

    @abstractmethod
    def _check_sprite_name(self, name: str) -> bool: ...

    def identify(self, im: Image.Image, name: str) -> str | None:
        im = im.crop(self.sprite_coords)

        matching = {}
        for key, val in self.sprites.items():
            distance = self._get_sprite_distance(im, val, self.sprite_max_distance)
            if distance is not None:
                matching[key] = distance
        if matching:
            res = min(matching.keys(), key=lambda x: matching[x])
            print(f"{self.dir_name}: found {res} with distance {matching[res]}")
            return res

        self.unnamed_sprites_path.mkdir(parents=True, exist_ok=True)
        im.save(self.unnamed_sprites_path / f"{name}.png")

        return None


class GameIcons(SingleSprites):
    dir_name = "game_icons"

    sprite_coords = (1185, 512, 1227, 554)
    sprite_max_distance = 4096

    def _check_sprite_name(self, name: str) -> bool:
        return (self.base_path / name).is_dir()


class BoxNumbers(SingleSprites):
    dir_name = "box_numbers"

    sprite_coords = (1095, 522, 1124, 541)
    sprite_max_distance = 2048
    sprite_loose_match = False

    def _check_sprite_name(self, name: str) -> bool:
        try:
            int(name)
        except ValueError:
            return False
        else:
            return True


class BoxSprites(BaseSprites):
    dir_name = "box_sprites"

    box_rows = 5
    box_cols = 6

    sprite_coords = (684, 128, 1220, 508)
    sprite_empty_max_distance = 1024
    sprite_max_distance = 4096

    sprite_width = 76
    sprite_height = 76
    offset_x = 16
    offset_y = 0

    @functools.cached_property
    def sprites(
        self,
    ) -> dict[tuple[int, int, int], tuple[str, list[ImageFile.ImageFile]]]:
        sprites: dict[tuple[int, int, int], tuple[str, list[ImageFile.ImageFile]]] = {}
        for f in self.sprites_path.glob("*.png"):
            if f.stem == "empty":
                pass
            elif key := self._get_sprite_key(f.stem):
                with Image.open(f) as im:
                    im.load()
                    if key not in sprites:
                        sprites[key] = (f.stem, [])
                    sprites[key][1].append(im)
            else:
                f.unlink()

        return sprites

    def _get_sprite_key(self, name: str) -> tuple[int, int, int] | None:
        if name == "egg":
            return (-1, 0, 0)

        parts = name.split("_")
        try:
            species = next(
                i
                for i, x in enumerate(PKHeX.Core.GameInfo.Strings.Species)
                if x == parts[0]
            )
        except StopIteration:
            return None

        if len(parts) >= 2 and parts[1] in ("m", "f"):
            del parts[1]

        try:
            form = int(parts[1]) if len(parts) >= 2 else 0
        except ValueError:
            return None

        try:
            form_argument = int(parts[2]) if len(parts) >= 3 else 0
        except ValueError:
            return None

        return (species, form, form_argument)

    def identify_all(
        self, im: Image.Image, game_icon: str, box_id: int, expected: list[PKM]
    ) -> list[tuple[int, int, int] | None]:
        all_sprites_path = self.sprites_path / "all" / game_icon
        all_sprites_path.mkdir(parents=True, exist_ok=True)
        im = im.crop(self.sprite_coords)
        im.save(all_sprites_path / f"{box_id + 1}.png")
        with Image.open(self.sprites_path / "empty.png") as empty_im:
            diff = ImageChops.difference(empty_im, im).convert(
                "L", dither=Image.Dither.NONE
            )
        mask = Image.eval(diff, lambda x: 0 if x < 15 else 255)
        blank = Image.eval(im, lambda x: 0)  # noqa: ARG005
        im_masked = Image.composite(im, blank, mask)
        im_masked.save(all_sprites_path / f"{box_id + 1}-masked.png")

        data = []
        for row in range(self.box_rows):
            for col in range(self.box_cols):
                slot_id = row * self.box_cols + col
                x1 = col * (self.sprite_width + self.offset_x)
                y1 = row * (self.sprite_height + self.offset_y)
                x2 = x1 + self.sprite_width
                y2 = y1 + self.sprite_height
                coords = (x1, y1, x2, y2)
                try:
                    expected_key = expected[slot_id].key
                except IndexError:
                    expected_key = (0, 0, 0)
                cropped_im = im_masked.crop(coords)
                cropped_im.save(all_sprites_path / f"{box_id + 1}-{slot_id + 1}.png")
                data.append(
                    self._identify(cropped_im, game_icon, box_id, slot_id, expected_key)
                )

        return data

    def _identify(
        self,
        im: Image.Image,
        game_icon: str,
        box_id: int,
        slot_id: int,
        expected_key: tuple[int, int, int],
    ) -> tuple[int, int, int] | None:
        if all(x == (0, 0, 0) for x in im.getdata()):  # type: ignore[attr-defined]
            return (0, 0, 0)  # empty

        if expected_key and expected_key in self.sprites:
            name, pkm_ims = self.sprites[expected_key]
            min_distance = self.sprite_max_distance
            for pkm_im in pkm_ims:
                new_distance = self._get_sprite_distance(im, pkm_im, min_distance)
                if new_distance is not None:
                    min_distance = new_distance
            if min_distance < self.sprite_max_distance:
                print(
                    f"{self.dir_name}: found expected {name} with distance {min_distance}"
                )
                return expected_key

        matching = {}
        for key, (_, pkm_ims) in self.sprites.items():
            min_distance = self.sprite_max_distance * 2
            for pkm_im in pkm_ims:
                new_distance = self._get_sprite_distance(im, pkm_im, min_distance)
                if new_distance is not None:
                    min_distance = new_distance
            if min_distance < self.sprite_max_distance * 2:
                matching[key] = min_distance
        if matching:
            best_match, best_match_distance = min(matching.items(), key=lambda x: x[1])
            best_match_name = self.sprites[best_match][0]
            if (
                expected_key
                and expected_key in matching
                and matching[expected_key] < best_match_distance * 2
            ):
                expected_name = self.sprites[expected_key][0]
                print(
                    f"{self.dir_name}: found expected {expected_name} with distance {matching[expected_key]} (best match was {best_match_name} with distance {best_match_distance})"
                )
                return expected_key
            print(
                f"{self.dir_name}: found best match {best_match_name} with distance {best_match_distance}"
            )
            return best_match

        self.unnamed_sprites_path.mkdir(parents=True, exist_ok=True)
        im.save(
            self.unnamed_sprites_path / f"{game_icon}-{box_id + 1}-{slot_id + 1}.png"
        )

        return None
