using UnrealBuildTool;
using System.IO;

// Pure HitProxy analysis shared by the editor viewport capture and the
// editor commandlet.  It remains Editor-only because its input types are
// editor selection proxies.  This module deliberately owns no viewport,
// render target, world loading, file IO, or JSON protocol code.
public class NeuroMapCaptureCore : ModuleRules
{
    public NeuroMapCaptureCore(ReadOnlyTargetRules Target) : base(Target)
    {
        PCHUsage = ModuleRules.PCHUsageMode.UseExplicitOrSharedPCHs;
        PrivateIncludePaths.Add(Path.GetFullPath(Path.Combine(
            ModuleDirectory, "..", "NeuroMapCompat", "Public")));
        // Private/Tests contains lightweight editor automation coverage.

        PublicDependencyModuleNames.AddRange(new string[]
        {
            "Core",
            "CoreUObject",
            "Engine",
            // Landscape: ULandscapeComponent::GetWeightmapLayerAllocations lets
            // the HitProxy analysis split terrain pixels by painted layer
            // (grass/soil/...) instead of one opaque "terrain" subject. Reading
            // a component's layer allocation is the same abstraction level as
            // reading a StaticMeshComponent's mesh, so this does not violate the
            // module's "no world loading / rendering" scope.
            "Landscape",
        });

        PrivateDependencyModuleNames.Add("UnrealEd");
    }
}
