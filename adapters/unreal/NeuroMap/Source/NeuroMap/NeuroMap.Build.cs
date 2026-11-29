using UnrealBuildTool;
using System.IO;
public class NeuroMap : ModuleRules {
 public NeuroMap(ReadOnlyTargetRules Target) : base(Target) {
  PCHUsage = PCHUsageMode.UseExplicitOrSharedPCHs;
  PrivateIncludePaths.Add(Path.Combine(ModuleDirectory, "Private"));
  PrivateIncludePaths.Add(Path.GetFullPath(Path.Combine(ModuleDirectory, "..", "NeuroMapCompat", "Public")));
  PublicDependencyModuleNames.AddRange(new string[] {"Core","CoreUObject","Engine","Json","Landscape","LandscapeEditor","Foliage","UnrealEd","LevelEditor","Slate","SlateCore","InputCore","ImageWrapper","Projects","RenderCore","RHI","NeuroMapCaptureCore","NeuroMapLevelSearch"});
 }
}
