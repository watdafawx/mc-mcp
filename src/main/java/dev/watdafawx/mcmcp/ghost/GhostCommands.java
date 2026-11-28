package dev.watdafawx.mcmcp.ghost;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.function.Supplier;

import com.mojang.brigadier.CommandDispatcher;
import com.mojang.brigadier.arguments.IntegerArgumentType;
import com.mojang.brigadier.arguments.StringArgumentType;
import com.mojang.brigadier.context.CommandContext;
import com.mojang.brigadier.suggestion.SuggestionProvider;
import com.mojang.brigadier.suggestion.SuggestionsBuilder;

import net.minecraft.ChatFormatting;
import net.minecraft.client.Minecraft;
import net.minecraft.commands.CommandSourceStack;
import net.minecraft.commands.Commands;
import net.minecraft.commands.SharedSuggestionProvider;
import net.minecraft.network.chat.Component;
import net.neoforged.neoforge.client.event.RegisterClientCommandsEvent;
import net.neoforged.neoforge.common.NeoForge;

import dev.watdafawx.mcmcp.mcp.McpServer;

/** Client-side /ghost commands (ghosts live only in this client's memory). */
public final class GhostCommands {
    private GhostCommands() {}

    public static void init() {
        NeoForge.EVENT_BUS.addListener((RegisterClientCommandsEvent e) -> register(e.getDispatcher()));
    }

    private static final SuggestionProvider<CommandSourceStack> IDS = (ctx, b) -> {
        List<String> ids = new ArrayList<>();
        ids.add("*");
        for (Ghost g : GhostStore.all()) ids.add(g.id);
        return SharedSuggestionProvider.suggest(ids, b);
    };

    private static final SuggestionProvider<CommandSourceStack> SCHEMATICS =
            (ctx, b) -> SharedSuggestionProvider.suggest(GhostImport.available(), b);

    private static final SuggestionProvider<CommandSourceStack> STYLES =
            (ctx, b) -> SharedSuggestionProvider.suggest(GhostGenerate.styles(), b);

    /** Free-form tail of /ghost generate <style> [x z] [kit] [layout]: completes the last word with kits and layouts. */
    private static final SuggestionProvider<CommandSourceStack> TAIL = (ctx, b) -> {
        String rest = b.getRemaining();
        int sp = rest.lastIndexOf(' ');
        SuggestionsBuilder w = b.createOffset(b.getStart() + sp + 1);
        List<String> all = new ArrayList<>(GhostGenerate.kits());
        all.addAll(GhostGenerate.layouts());
        all.addAll(List.of("look", "here", "nofit"));
        return SharedSuggestionProvider.suggest(all, w);
    };

    /** Tail of /ghost area <style> [look|here|x z] [layout]. */
    private static final SuggestionProvider<CommandSourceStack> AREA_TAIL = (ctx, b) -> {
        String rest = b.getRemaining();
        int sp = rest.lastIndexOf(' ');
        SuggestionsBuilder w = b.createOffset(b.getStart() + sp + 1);
        List<String> all = new ArrayList<>(List.of("look", "here"));
        all.addAll(GhostGenerate.layouts());
        return SharedSuggestionProvider.suggest(all, w);
    };

    /** Tail of /ghost suggest [look|here|x z] [r=N] [nooverlay]. */
    private static final SuggestionProvider<CommandSourceStack> SUGGEST_TAIL = (ctx, b) -> {
        String rest = b.getRemaining();
        int sp = rest.lastIndexOf(' ');
        SuggestionsBuilder w = b.createOffset(b.getStart() + sp + 1);
        return SharedSuggestionProvider.suggest(List.of("look", "here", "nooverlay", "r=16", "r=24", "r=32", "r=40"), w);
    };

    private static final SuggestionProvider<CommandSourceStack> ON_OFF =
            (ctx, b) -> SharedSuggestionProvider.suggest(List.of("on", "off"), b);

    /** /ghost xray|solid [on|off]: toggles without an argument. */
    private static int mode(boolean xray, String arg) {
        return guard(() -> {
            boolean cur = xray ? GhostRenderer.xray : GhostRenderer.solid;
            boolean now;
            if (arg == null) now = !cur;
            else switch (arg.toLowerCase(Locale.ROOT)) {
                case "on", "true" -> now = true;
                case "off", "false" -> now = false;
                default -> throw new IllegalArgumentException("use on or off");
            }
            if (xray) GhostRenderer.xray = now;
            else GhostRenderer.solid = now;
            say(ChatFormatting.GREEN, (xray ? "xray " : "solid ") + (now ? "on" : "off")
                    + (xray ? (now ? " (ghosts draw over terrain)" : " (terrain hides ghosts)")
                            : (now ? " (ghosts fully opaque)" : " (ghosts see-through)")));
            return 1;
        });
    }

    private static void register(CommandDispatcher<CommandSourceStack> d) {
        d.register(Commands.literal("ghost")
                .then(Commands.literal("hide").executes(c -> show("*", false))
                        .then(Commands.argument("id", StringArgumentType.greedyString()).suggests(IDS)
                                .executes(c -> show(StringArgumentType.getString(c, "id"), false))))
                .then(Commands.literal("show").executes(c -> show("*", true))
                        .then(Commands.argument("id", StringArgumentType.greedyString()).suggests(IDS)
                                .executes(c -> show(StringArgumentType.getString(c, "id"), true))))
                .then(Commands.literal("xray").executes(c -> mode(true, null))
                        .then(Commands.argument("state", StringArgumentType.word()).suggests(ON_OFF)
                                .executes(c -> mode(true, StringArgumentType.getString(c, "state")))))
                .then(Commands.literal("solid").executes(c -> mode(false, null))
                        .then(Commands.argument("state", StringArgumentType.word()).suggests(ON_OFF)
                                .executes(c -> mode(false, StringArgumentType.getString(c, "state")))))
                .then(Commands.literal("freecam").executes(c -> freeCam(null))
                        .then(Commands.argument("state", StringArgumentType.word()).suggests(ON_OFF)
                                .executes(c -> freeCam(StringArgumentType.getString(c, "state")))))
                .then(Commands.literal("export").executes(c -> exportCmd(null, "litematic"))
                        .then(Commands.argument("name", StringArgumentType.word())
                                .executes(c -> exportCmd(StringArgumentType.getString(c, "name"), "litematic"))
                                .then(Commands.argument("format", StringArgumentType.word())
                                        .suggests((ctx, b) -> SharedSuggestionProvider.suggest(List.of("litematic", "schem", "nbt"), b))
                                        .executes(c -> exportCmd(StringArgumentType.getString(c, "name"),
                                                StringArgumentType.getString(c, "format"))))))
                .then(Commands.literal("list").executes(c -> list()))
                .then(Commands.literal("undo").executes(c -> undo()))
                .then(Commands.literal("gui").executes(c -> gui()))
                .then(Commands.literal("stop").executes(c -> stop()))
                .then(Commands.literal("clear").executes(c -> clear("*"))
                        .then(Commands.argument("id", StringArgumentType.greedyString()).suggests(IDS)
                                .executes(c -> clear(StringArgumentType.getString(c, "id")))))
                .then(Commands.literal("import")
                        .then(Commands.argument("name", StringArgumentType.string()).suggests(SCHEMATICS)
                                .executes(c -> importSchem(StringArgumentType.getString(c, "name"), null))
                                .then(Commands.argument("x", IntegerArgumentType.integer())
                                        .then(Commands.argument("y", IntegerArgumentType.integer())
                                                .then(Commands.argument("z", IntegerArgumentType.integer())
                                                        .executes(c -> importSchem(StringArgumentType.getString(c, "name"),
                                                                new net.minecraft.core.BlockPos(IntegerArgumentType.getInteger(c, "x"),
                                                                        IntegerArgumentType.getInteger(c, "y"),
                                                                        IntegerArgumentType.getInteger(c, "z")))))))))
                .then(Commands.literal("area")
                        .then(Commands.literal("move")
                                .then(Commands.argument("dx", IntegerArgumentType.integer())
                                        .then(Commands.argument("dz", IntegerArgumentType.integer())
                                                .executes(c -> areaMove(IntegerArgumentType.getInteger(c, "dx"),
                                                        IntegerArgumentType.getInteger(c, "dz"), 0)))))
                        .then(Commands.literal("rotate").executes(c -> areaMove(0, 0, 1)))
                        .then(Commands.literal("clear").executes(c -> areaClear()))
                        .then(Commands.argument("style", StringArgumentType.word()).suggests(STYLES)
                                .executes(c -> area(StringArgumentType.getString(c, "style"), ""))
                                .then(Commands.argument("args", StringArgumentType.greedyString()).suggests(AREA_TAIL)
                                        .executes(c -> area(StringArgumentType.getString(c, "style"),
                                                StringArgumentType.getString(c, "args"))))))
                .then(Commands.literal("suggest").executes(c -> suggest(""))
                        .then(Commands.argument("args", StringArgumentType.greedyString()).suggests(SUGGEST_TAIL)
                                .executes(c -> suggest(StringArgumentType.getString(c, "args")))))
                .then(Commands.literal("prompt")
                        .then(Commands.argument("text", StringArgumentType.greedyString())
                                .executes(c -> prompt(StringArgumentType.getString(c, "text"), null, false, false))))
                .then(Commands.literal("iterate")
                        .then(Commands.argument("text", StringArgumentType.greedyString())
                                .executes(c -> prompt(StringArgumentType.getString(c, "text"), null, false, true))))
                .then(Commands.literal("ref")
                        .then(Commands.argument("source", StringArgumentType.string())
                                .suggests((ctx, b) -> SharedSuggestionProvider.suggest(List.of("clip", "clipboard"), b))
                                .executes(c -> refCmd(StringArgumentType.getString(c, "source"), "", false))
                                .then(Commands.argument("text", StringArgumentType.greedyString())
                                        .executes(c -> refCmd(StringArgumentType.getString(c, "source"),
                                                StringArgumentType.getString(c, "text"), false)))))
                .then(Commands.literal("ref3d")
                        .then(Commands.argument("source", StringArgumentType.string())
                                .suggests((ctx, b) -> SharedSuggestionProvider.suggest(List.of("clip", "clipboard"), b))
                                .executes(c -> refCmd(StringArgumentType.getString(c, "source"), "", true))
                                .then(Commands.argument("text", StringArgumentType.greedyString())
                                        .executes(c -> refCmd(StringArgumentType.getString(c, "source"),
                                                StringArgumentType.getString(c, "text"), true)))))
                .then(Commands.literal("generate")
                        .then(Commands.literal("confirm").executes(c -> generateConfirm()))
                        .then(Commands.argument("style", StringArgumentType.word()).suggests(STYLES)
                                .executes(c -> generate(StringArgumentType.getString(c, "style"), ""))
                                .then(Commands.argument("args", StringArgumentType.greedyString()).suggests(TAIL)
                                        .executes(c -> generate(StringArgumentType.getString(c, "style"),
                                                StringArgumentType.getString(c, "args")))))));
    }

    private static void say(ChatFormatting color, String text) {
        GhostGenerate.chat(color, text);
    }

    private static int guard(Supplier<Integer> body) {
        try {
            return body.get();
        } catch (RuntimeException e) {
            say(ChatFormatting.RED, String.valueOf(e.getMessage()));
            return 0;
        }
    }

    private static int show(String id, boolean visible) {
        return guard(() -> {
            int n = GhostTools.setShown(id, visible, null);
            say(ChatFormatting.GREEN, (visible ? "shown " : "hidden ") + n + " ghost" + (n == 1 ? "" : "s"));
            return n;
        });
    }

    private static int importSchem(String name, net.minecraft.core.BlockPos at) {
        return guard(() -> {
            var r = GhostImport.importAs(name, null, at);
            say(ChatFormatting.GREEN, "imported '" + r.get("id") + "': " + r.get("blocks") + " blocks @ " + r.get("origin")
                    + (r.containsKey("skipped") ? " (" + r.get("skipped") + " skipped)" : ""));
            return (Integer) r.get("blocks");
        });
    }

    private static int clear(String id) {
        return guard(() -> {
            List<String> gone = GhostTools.clearGhosts(id);
            say(gone.isEmpty() ? ChatFormatting.YELLOW : ChatFormatting.GREEN,
                    "cleared " + gone.size() + " ghost" + (gone.size() == 1 ? "" : "s"));
            return gone.size();
        });
    }

    /** /ghost undo: puts the ghosts back the way they were before the last iterate (one step, in memory). */
    private static int undo() {
        return guard(() -> {
            int n = GhostStore.undo();
            if (n == 0) {
                say(ChatFormatting.YELLOW, "nothing to undo");
                return 0;
            }
            say(ChatFormatting.GREEN, "undid last edit (restored " + n + " ghost" + (n == 1 ? "" : "s") + ")");
            return n;
        });
    }

    private static int list() {
        return guard(() -> {
            List<Ghost> all = GhostStore.all();
            if (all.isEmpty()) {
                say(ChatFormatting.YELLOW, "no ghosts");
                return 0;
            }
            Minecraft mc = Minecraft.getInstance();
            say(ChatFormatting.WHITE, all.size() + " ghost" + (all.size() == 1 ? "" : "s") + ":");
            for (Ghost g : all) {
                String line;
                synchronized (GhostStore.LOCK) {
                    line = g.id + "  " + g.blocks.size() + " blocks  @ " + g.origin.getX() + " " + g.origin.getY() + " "
                            + g.origin.getZ() + (g.visible ? "" : "  [hidden]");
                }
                mc.gui.getChat().addMessage(Component.literal("  " + line).withStyle(ChatFormatting.GRAY));
            }
            return all.size();
        });
    }

    /**
     * What /ghost generate accepts, said plainly: the style list is the one the architect knows, the words after it are
     * kit/layout names (not the words "kit"/"layout"), and a free-text description belongs to the architect CLI, not here.
     */
    private static String generateUsage(String word) {
        return "unexpected '" + word + "'. /ghost generate builds one of the known styles; it does not take a free-text description.\n"
                + "  style:    " + String.join(" | ", GhostGenerate.styles()) + "\n"
                + "  words:    look | here | <x> <z> | <kit name> | <layout name> | nofit\n"
                + "            kits: " + String.join(" | ", GhostGenerate.kits()) + "\n"
                + "            layouts: " + String.join(" | ", GhostGenerate.layouts()) + "\n"
                + "  examples: /ghost generate gothic here\n"
                + "            /ghost generate steampunk look cyber_dark radial\n"
                + "            /ghost generate gothic 100 -200 nofit\n"
                + "  note:     the words 'kit' and 'layout' are not typed; put the kit and layout names themselves.\n"
                + "  free text: use /ghost prompt <description>, /ghost ref <clip|url|path> [description], "
                + "/ghost iterate <change>, or open the Ghost Builder screen (/ghost gui or G).";
    }

    private static int generate(String style, String tail) {
        return guard(() -> {
            Integer x = null, z = null;
            String kit = null, layout = null, target = null;
            boolean fit = true;
            String[] t = tail.trim().isEmpty() ? new String[0] : tail.trim().split("\s+");
            int i = 0;
            if (t.length >= 2 && isInt(t[0]) && isInt(t[1])) {
                x = Integer.parseInt(t[0]);
                z = Integer.parseInt(t[1]);
                i = 2;
            } else if (t.length >= 1 && isInt(t[0])) {
                throw new McpServer.ToolError("give both x and z, or neither. Example: /ghost generate gothic 100 -200");
            }
            for (; i < t.length; i++) {
                String w = t[i].toLowerCase(Locale.ROOT);
                if (w.equals("here") || w.equals("look")) target = w;
                else if (w.equals("nofit")) fit = false;
                else if (GhostGenerate.layouts().contains(w) && layout == null) layout = w;
                else if (GhostGenerate.kits().contains(w) && kit == null) kit = w;
                else throw new McpServer.ToolError(generateUsage(t[i]));
            }
            // no placement words and an area preview is up: build in that area
            boolean useArea = t.length == 0 && GhostArea.current() != null;
            if (useArea) say(ChatFormatting.GRAY, "using the previewed area (/ghost area clear to drop it)");
            Integer fx = x, fz = z;
            String fk = kit, fl = layout, ft = target, fs = style;
            boolean ff = fit, fu = useArea;
            runAsync("generate", () -> GhostGenerate.start(fs, fx, fz, fk, fl, ft, ff, fu));
            return 1;
        });
    }

    private static int prompt(String text, String ref, boolean clip, boolean iterate) {
        return prompt(text, ref, clip, iterate, false);
    }

    private static int prompt(String text, String ref, boolean clip, boolean iterate, boolean force3d) {
        return guard(() -> {
            runAsync(iterate ? "iterate" : "prompt",
                    () -> GhostGenerate.startPrompt(text, ref, clip, null, null, "look", null, iterate, force3d));
            return 1;
        });
    }

    private static int refCmd(String source, String text, boolean force3d) {
        String s = source == null ? "" : source.trim();
        boolean clip = s.equalsIgnoreCase("clip") || s.equalsIgnoreCase("clipboard") || s.equalsIgnoreCase("clipboard:");
        return prompt(text, clip ? null : s, clip, false, force3d);
    }

    private static int freeCam(String arg) {
        return guard(() -> {
            boolean now;
            if (arg == null) now = !GhostCamera.freeCam;
            else switch (arg.toLowerCase(Locale.ROOT)) {
                case "on", "true" -> now = true;
                case "off", "false" -> now = false;
                default -> throw new IllegalArgumentException("use on or off");
            }
            GhostCamera.freeCam = now;
            if (!now) GhostCamera.clear();
            say(ChatFormatting.GREEN, "freecam " + (now ? "on (architect views use detached camera, no cheats/tp)" : "off (architect views use spectator /tp)"));
            return 1;
        });
    }

    private static int exportCmd(String name, String format) {
        return guard(() -> {
            GhostGenerate.Job last = GhostGenerate.latest();
            String ids = "*";
            String defaultName = "ghost_" + java.time.LocalTime.now().format(java.time.format.DateTimeFormatter.ofPattern("HHmmss"));
            if (last != null && !last.ghostIds().isEmpty()) {
                ids = last.id + "/";
                defaultName = last.id;
            }
            String outName = (name == null || name.isBlank()) ? defaultName : name;
            var r = GhostTools.exportGhosts(ids, outName, format, "mc-mcp", null);
            say(ChatFormatting.GREEN, "exported " + r.get("blocks") + " blocks -> " + r.get("path"));
            return 1;
        });
    }

    private static int generateConfirm() {
        return guard(() -> {
            runAsync("generate", () -> GhostGenerate.start(null, null, null, null, null, null, true, true));
            return 1;
        });
    }

    /** /ghost gui: the ghost builder screen (same commands, buttons instead of typing). */
    private static int gui() {
        Minecraft mc = Minecraft.getInstance();
        mc.execute(GhostScreen::open);
        return 1;
    }

    /** /ghost stop: cancels the running generate job and kills its architect process. */
    private static int stop() {
        return guard(() -> {
            if (!GhostGenerate.stop()) {
                say(ChatFormatting.YELLOW, "no generate job running");
                return 0;
            }
            return 1;
        });
    }

    /** The survey blocks on the game thread while waiting, so start() runs on a worker. */
    private static void runAsync(String name, Supplier<Object> body) {
        Thread t = new Thread(() -> {
            try {
                body.get();
            } catch (RuntimeException e) {
                say(ChatFormatting.RED, String.valueOf(e.getMessage()));
            }
        }, "mcmcp-ghost-" + name);
        t.setDaemon(true);
        t.start();
    }

    private static int area(String style, String tail) {
        return guard(() -> {
            Integer x = null, z = null;
            String target = null, layout = null;
            String[] t = tail.trim().isEmpty() ? new String[0] : tail.trim().split("\s+");
            int i = 0;
            if (t.length >= 2 && isInt(t[0]) && isInt(t[1])) {
                x = Integer.parseInt(t[0]);
                z = Integer.parseInt(t[1]);
                i = 2;
            } else if (t.length >= 1 && isInt(t[0])) {
                throw new McpServer.ToolError("give both x and z, or neither");
            }
            for (; i < t.length; i++) {
                String w = t[i].toLowerCase(Locale.ROOT);
                if (w.equals("here") || w.equals("look")) target = w;
                else if (GhostGenerate.layouts().contains(w) && layout == null) layout = w;
                else throw new McpServer.ToolError("unexpected '" + t[i] + "'. Usage: /ghost area <style> [look|here|x z] [layout]");
            }
            Integer fx = x, fz = z;
            String ft = target, fl = layout;
            GhostArea.async("preview", () -> GhostArea.preview(style, ft, fx, fz, fl));
            return 1;
        });
    }

    private static int suggest(String tail) {
        return guard(() -> {
            Integer x = null, z = null;
            String target = null;
            int radius = GhostSuggest.DEFAULT_RADIUS;
            boolean overlay = true;
            String[] t = tail.trim().isEmpty() ? new String[0] : tail.trim().split("\\s+");
            int i = 0;
            if (t.length >= 2 && isInt(t[0]) && isInt(t[1])) {
                x = Integer.parseInt(t[0]);
                z = Integer.parseInt(t[1]);
                i = 2;
            } else if (t.length >= 1 && isInt(t[0])) {
                throw new McpServer.ToolError("give both x and z, or neither");
            }
            String usage = "Usage: /ghost suggest [look|here|x z] [r=8..40] [nooverlay]";
            for (; i < t.length; i++) {
                String w = t[i].toLowerCase(Locale.ROOT);
                if (w.equals("here") || w.equals("look")) target = w;
                else if (w.equals("nooverlay")) overlay = false;
                else if (w.startsWith("r=") && isInt(w.substring(2))) radius = Integer.parseInt(w.substring(2));
                else throw new McpServer.ToolError("unexpected '" + t[i] + "'. " + usage);
            }
            Integer fx = x, fz = z;
            String ft = target;
            int fr = radius;
            boolean fo = overlay;
            runAsync("suggest", () -> GhostSuggest.start(ft, fx, fz, fr, fo));
            return 1;
        });
    }

    private static int areaMove(int dx, int dz, int turns) {
        return guard(() -> {
            GhostArea.async("adjust", () -> GhostArea.adjust(dx, dz, turns));
            return 1;
        });
    }

    private static int areaClear() {
        return guard(() -> {
            say(ChatFormatting.GREEN, GhostArea.clear() ? "area cleared" : "no area");
            return 1;
        });
    }

    private static boolean isInt(String s) {
        try {
            Integer.parseInt(s);
            return true;
        } catch (NumberFormatException e) {
            return false;
        }
    }
}
