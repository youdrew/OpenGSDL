#pragma once

#include "NeuroMapAssetRegistryCompat.h"
#include "Compatibility/NeuroEditorStyleCompat.h"
#include "Layout/Geometry.h"
#include "Misc/MessageDialog.h"
#include "Styling/SlateStyle.h"
#include "Materials/Material.h"
#include "Widgets/Layout/SSplitter.h"

using FNeuroMapEditorStyle = FNeuroEditorStyle;

FORCEINLINE FName NeuroMapEditorStyleSetName()
{
    return GetNeuroEditorStyleSetName();
}

FORCEINLINE float NeuroMapSplitterSlotSize(const SSplitter::FSlot& Slot)
{
#if ENGINE_MAJOR_VERSION >= 5
    return Slot.GetSizeValue();
#else
    return Slot.SizeValue.Get();
#endif
}

FORCEINLINE TArray<UMaterialExpression*> NeuroMapMaterialExpressions(
    UMaterial* Material)
{
    TArray<UMaterialExpression*> Result;
#if ENGINE_MAJOR_VERSION >= 5
    for (UMaterialExpression* Expression : Material->GetExpressions())
    {
        Result.Add(Expression);
    }
#else
    Result = Material->Expressions;
#endif
    return Result;
}

FORCEINLINE EAppReturnType::Type NeuroMapOpenMessageDialog(
    EAppMsgType::Type MessageType, EAppReturnType::Type DefaultValue,
    const FText& Message, const FText& Title)
{
#if ENGINE_MAJOR_VERSION >= 5
    return FMessageDialog::Open(MessageType, DefaultValue, Message, Title);
#else
    return FMessageDialog::Open(MessageType, DefaultValue, Message, &Title);
#endif
}

FORCEINLINE FPaintGeometry NeuroMapPaintGeometry(
    const FGeometry& Geometry, const FVector2D& Offset, const FVector2D& Size)
{
#if ENGINE_MAJOR_VERSION >= 5
    return Geometry.ToPaintGeometry(
        FVector2f(Size), FSlateLayoutTransform(FVector2f(Offset)));
#else
    return Geometry.ToPaintGeometry(Offset, Size);
#endif
}
